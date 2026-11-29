"""Tests for the conversion engine against Telegram's sticker requirements."""

from __future__ import annotations

import asyncio
import io
import re
import subprocess

import pytest
from PIL import Image

from stickers_bot import media
from stickers_bot.media import (
    FFMPEG,
    ConversionError,
    EditOptions,
    animated_source,
    aspect_label,
    compute_layout,
    render_static,
    render_video,
    single_frame,
)
from stickers_bot.service import auto_short_name, full_name, slugify

SHAPES = ["crop", "fit", "original", "circle", "rounded"]


@pytest.mark.parametrize("size", [512, 100])
@pytest.mark.parametrize("src", [(1200, 800), (300, 1000), (640, 640)])
@pytest.mark.parametrize("shape", SHAPES)
def test_layout_has_one_side_exactly_size(size: int, src: tuple[int, int], shape: str) -> None:
    lay = compute_layout(*src, EditOptions(shape=shape, size=size), even=True)
    assert max(lay.canvas) == size and min(lay.canvas) <= size
    x, y = lay.offset
    assert x + lay.content[0] <= lay.canvas[0] and y + lay.content[1] <= lay.canvas[1]
    assert lay.content[0] % 2 == 0 and lay.content[1] % 2 == 0  # yuv420 needs even sizes


def test_aspect_label() -> None:
    assert aspect_label(512, 512) == "1:1"
    assert aspect_label(1200, 800) == "3:2"
    assert aspect_label(512, 341) == "≈3:2"


def test_static_sticker_meets_limits() -> None:
    buf = io.BytesIO()
    Image.effect_noise((1500, 1000), 120).convert("RGB").save(buf, "JPEG")
    result = render_static(buf.getvalue(), EditOptions())
    assert (result.width, result.height) == (512, 512) and len(result.data) <= media.STATIC_LIMIT
    assert result.source_size == (1500, 1000)


def test_huge_image_is_rejected_before_decoding() -> None:
    buf = io.BytesIO()
    Image.new("1", (8000, 8000)).save(buf, "PNG")  # 64 MP, but only a few KB on disk
    with pytest.raises(ConversionError, match="too large"):
        render_static(buf.getvalue(), EditOptions())


def test_decompression_bomb_gets_a_friendly_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pillow raises its own error for images far above its limit, before our pixel check runs
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    buf = io.BytesIO()
    Image.new("RGB", (100, 100)).save(buf, "PNG")
    with pytest.raises(ConversionError, match="too large"):
        render_static(buf.getvalue(), EditOptions())
    assert not media.has_transparency(buf.getvalue())


@pytest.mark.parametrize("title", ["", "123", "a" * 80, "My Very Long Sticker Pack Title Goes Here", "кошки"])
def test_auto_link_fits_the_longest_bot_username(title: str) -> None:
    username = "b" * 32
    short = auto_short_name(title)
    # Telegram's rules: latin letters, digits and _, starts with a letter, no "__", at most 64 in total
    assert re.fullmatch(r"[a-z][a-z0-9_]*", short) and "__" not in short and not short.endswith("_")
    assert len(full_name(short, username)) <= 64


def test_ffmpeg_is_killed_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    procs = []
    original = asyncio.create_subprocess_exec

    async def spy(*args, **kwargs):
        proc = await original(*args, **kwargs)
        procs.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    endless = (FFMPEG, "-f", "lavfi", "-i", "testsrc", "-f", "null", "-")
    with pytest.raises(ConversionError, match="too long"):
        asyncio.run(media._run(*endless, limit=0.5))
    assert procs[0].returncode is not None  # reaped, not left running or as a zombie


def test_video_sticker_keeps_transparency_on_re_render(tmp_path) -> None:
    src = tmp_path / "wide.mp4"
    lavfi = ["-f", "lavfi", "-i", "testsrc2=size=640x360:rate=60", "-t", "4"]
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *lavfi, str(src)], check=True)

    async def convert() -> media.RenderResult:
        first = await render_video(src.read_bytes(), EditOptions(shape="original"))
        assert (first.width, first.height) == (512, 288) and first.too_long
        # re-rendering an existing VP9 sticker must decode its alpha channel
        return await render_video(first.data, EditOptions(shape="fit"))

    result = asyncio.run(convert())
    assert (result.width, result.height) == (512, 512)
    assert len(result.data) <= media.VIDEO_LIMIT and result.duration <= 3

    out, frame = tmp_path / "out.webm", tmp_path / "frame.png"
    out.write_bytes(result.data)
    decode = [FFMPEG, "-y", "-loglevel", "error", "-c:v", "libvpx-vp9", "-i", str(out), "-frames:v", "1"]
    subprocess.run([*decode, str(frame)], check=True)
    rgba = Image.open(frame).convert("RGBA")
    assert rgba.getpixel((5, 5))[3] == 0 and rgba.getpixel((256, 256))[3] == 255


@pytest.mark.parametrize(
    ("title", "slug"),
    [
        ("tay", "tay"),
        ("My Cats!", "my_cats"),
        ("2024 memes", "pack_2024_memes"),
        ("врум врум", "vrum_vrum"),
        ("котокот", "kotokot"),
        ("Щука и ёж", "shchuka_i_ezh"),
        ("подъезд", "podezd"),
        ("🐱🐱", ""),
        ("", ""),
    ],
)
def test_slugify(title: str, slug: str) -> None:
    assert slugify(title) == slug


@pytest.mark.parametrize("shape", SHAPES)
def test_semi_transparent_pixels_keep_their_alpha(shape: str) -> None:
    buf = io.BytesIO()
    Image.new("RGBA", (600, 600), (200, 50, 50, 128)).save(buf, "PNG")
    result = render_static(buf.getvalue(), EditOptions(shape=shape))
    assert Image.open(io.BytesIO(result.data)).getpixel((256, 256))[3] == 128


def test_video_keeps_its_own_transparency(tmp_path) -> None:
    src = tmp_path / "half.webm"
    left_clear = "color=red:s=512x512:d=2,format=rgba,geq=r='255':g='0':b='0':a='if(lt(X,256),0,255)'"
    lavfi = ["-f", "lavfi", "-i", left_clear, "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-t", "2"]
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *lavfi, str(src)], check=True)

    result = asyncio.run(render_video(src.read_bytes(), EditOptions(shape="crop")))
    out, frame = tmp_path / "out.webm", tmp_path / "frame.png"
    out.write_bytes(result.data)
    decode = [FFMPEG, "-y", "-loglevel", "error", "-c:v", "libvpx-vp9", "-i", str(out), "-frames:v", "1"]
    subprocess.run([*decode, str(frame)], check=True)
    rgba = Image.open(frame).convert("RGBA")
    assert rgba.getpixel((100, 256))[3] == 0 and rgba.getpixel((400, 256))[3] == 255


def test_a_one_frame_video_is_a_picture(tmp_path) -> None:
    left_clear = "color=red:s=512x512,format=rgba,geq=r='255':g='0':b='0':a='if(lt(X,256),0,255)'"
    encode = ["-f", "lavfi", "-i", left_clear, "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p"]
    one, many = tmp_path / "one.webm", tmp_path / "many.webm"
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *encode, "-frames:v", "1", str(one)], check=True)
    subprocess.run([FFMPEG, "-y", "-loglevel", "error", *encode, "-t", "1", str(many)], check=True)

    still = asyncio.run(single_frame(one.read_bytes()))
    assert still is not None
    rgba = Image.open(io.BytesIO(still)).convert("RGBA")
    assert rgba.size == (512, 512)
    assert rgba.getpixel((100, 256))[3] == 0 and rgba.getpixel((400, 256))[3] == 255
    assert asyncio.run(single_frame(many.read_bytes())) is None


def test_square_fills_the_square_even_from_a_padded_sticker() -> None:
    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    canvas.paste(Image.new("RGBA", (512, 401), (220, 90, 60, 255)), (0, 55))
    buf = io.BytesIO()
    canvas.save(buf, "WEBP")
    assert media.visible_size(buf.getvalue()) == (512, 401)

    result = render_static(buf.getvalue(), EditOptions(shape="crop"))
    out = Image.open(io.BytesIO(result.data)).convert("RGBA")
    assert out.size == (512, 512) and out.getchannel("A").getextrema() == (255, 255)


def test_heic_photos_open() -> None:
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), (10, 120, 200)).save(buf, "HEIF")
    assert render_static(buf.getvalue(), EditOptions()).source_size == (800, 600)


def test_animated_images_are_recognised() -> None:
    frames = [Image.new("RGBA", (200, 200), c) for c in ((255, 0, 0, 255), (0, 0, 255, 128))]
    webp = io.BytesIO()
    frames[0].save(webp, "WEBP", save_all=True, append_images=frames[1:], duration=150, loop=0)
    apng = animated_source(webp.getvalue())
    assert apng and Image.open(io.BytesIO(apng)).n_frames == 2  # repacked for any ffmpeg

    still = io.BytesIO()
    frames[0].save(still, "PNG")
    assert animated_source(still.getvalue()) is None

    huge = io.BytesIO()
    big = [Image.new("RGB", (4000, 4000), c) for c in ((0, 0, 0), (255, 255, 255), (9, 9, 9), (99, 99, 99))]
    big[0].save(huge, "GIF", save_all=True, append_images=big[1:])
    with pytest.raises(ConversionError, match="too long or too large"):
        animated_source(huge.getvalue())


def test_draft_numbers_do_not_start_over_after_a_restart() -> None:
    import importlib

    from stickers_bot import drafts

    reloaded = importlib.reload(drafts)  # what a restart does to the module
    assert reloaded.Draft().id > 1_700_000_000_000  # starts from the clock, not from 1


def test_health_page_answers_on_the_given_port() -> None:
    import socket

    import aiohttp
    from aiogram import Bot, Dispatcher

    from stickers_bot import serve, web_app

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    async def scenario() -> tuple[int, str]:
        async with Bot("123456:TEST-token") as bot:
            runner = await serve(port, web_app(Dispatcher(), bot))
            try:
                url = f"http://127.0.0.1:{port}/"
                async with aiohttp.ClientSession() as session, session.get(url) as resp:
                    return resp.status, await resp.text()
            finally:
                await runner.cleanup()

    status, text = asyncio.run(scenario())
    assert status == 200 and "running" in text


def test_postgres_queries_and_connection_string() -> None:
    from stickers_bot.db import numbered, postgres_dsn

    assert numbered("UPDATE packs SET name = ? WHERE id = ?") == "UPDATE packs SET name = $1 WHERE id = $2"
    url = "postgresql://u:p@ep-x.eu-central-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
    assert postgres_dsn(url) == "postgresql://u:p@ep-x.eu-central-1.aws.neon.tech/neondb?sslmode=require"


def test_edit_or_send_never_duplicates_a_screen() -> None:
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText

    from stickers_bot.service import edit_or_send

    class FakeMessage:
        def __init__(self, error: str | None) -> None:
            self.error, self.edited, self.sent = error, 0, 0

        async def edit_text(self, *_: object, **__: object) -> None:
            if self.error:
                raise TelegramBadRequest(EditMessageText(text="x"), self.error)
            self.edited += 1

        async def answer(self, *_: object, **__: object) -> None:
            self.sent += 1

    def show(error: str | None, edit: bool = True) -> FakeMessage:
        message = FakeMessage(error)
        asyncio.run(edit_or_send(message, "text", None, edit))  # type: ignore[arg-type]
        return message

    assert (show(None).edited, show(None).sent) == (1, 0)
    same = show("Bad Request: message is not modified: specified new message content is the same")
    assert (same.edited, same.sent) == (0, 0)  # already on screen: nothing new
    gone = show("Bad Request: message can't be edited")
    assert gone.sent == 1  # too old to edit: show it as a new message
    assert show(None, edit=False).sent == 1


def test_an_old_sqlite_database_gets_the_new_columns(tmp_path) -> None:
    import sqlite3

    from stickers_bot.db import Database

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE packs (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, "
        "user_id INTEGER NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'regular', "
        "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);"
        "INSERT INTO packs (name, user_id, title) VALUES ('cats_by_bot', 7, 'Cats');"
    )
    con.close()

    async def scenario() -> None:
        db = Database(path)
        await db.init()
        pack = await db.get_pack("cats_by_bot", 7)
        assert pack is not None and pack.shape == "crop"  # the pack survives, with the default shape
        assert await db.last_used_pack_id(7) is None
        await db.mark_used(pack.id)
        assert await db.last_used_pack_id(7) == pack.id
        await db.close()

    asyncio.run(scenario())
