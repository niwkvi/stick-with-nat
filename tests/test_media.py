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
    aspect_label,
    compute_layout,
    render_static,
    render_video,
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
    [("tay", "tay"), ("My Cats!", "my_cats"), ("2024 memes", "pack_2024_memes"), ("кошки", ""), ("", "")],
)
def test_slugify(title: str, slug: str) -> None:
    assert slugify(title) == slug
