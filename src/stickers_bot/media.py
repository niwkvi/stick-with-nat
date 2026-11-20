"""Image and video to Telegram sticker conversion.

Telegram requirements: one side exactly 512 px (custom emoji: 100x100), static PNG/WEBP,
video WEBM VP9 without audio, at most 3 s, 30 fps and 256 KB. Static and video share
one `Layout`, so shapes look identical in both.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import tempfile
from dataclasses import dataclass
from math import gcd
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageChops, ImageDraw, ImageOps, ImageSequence
from pillow_heif import register_heif_opener

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
register_heif_opener()  # iPhone photos sent as files are HEIC
logger = logging.getLogger(__name__)

STATIC_LIMIT = 512 * 1024
VIDEO_LIMIT = 256 * 1024
MAX_SECONDS = 2.95  # a bit under 3 s: container timestamps can round the duration up
FPS = 30
MAX_PIXELS = 50_000_000  # decompression-bomb guard, well above any real photo
FFMPEG_TIMEOUT = 120
# speeding up decodes the whole clip, so longer sources would tie up a worker for minutes
MAX_SPEEDUP_SOURCE = 30

SQUARE_SHAPES = ("crop", "circle", "rounded")
COMMON_RATIOS = [(1, 1), (5, 4), (4, 3), (3, 2), (16, 9), (2, 1), (21, 9)]


class ConversionError(Exception):
    """Human-readable conversion failure."""


@dataclass
class EditOptions:
    shape: str = "crop"
    speed_up: bool = False  # for long videos: speed up instead of trimming
    size: int = 512


@dataclass
class Layout:
    canvas: tuple[int, int]
    content: tuple[int, int]
    offset: tuple[int, int]
    square_crop: bool


@dataclass
class MediaInfo:
    width: int
    height: int
    duration: float | None = None
    codec: str = ""


@dataclass
class RenderResult:
    data: bytes
    width: int
    height: int
    source_size: tuple[int, int]
    duration: float | None = None
    source_duration: float | None = None

    @property
    def kb(self) -> int:
        return max(1, round(len(self.data) / 1024))

    @property
    def too_long(self) -> bool:
        return (self.source_duration or 0) > MAX_SECONDS

    @property
    def can_speed_up(self) -> bool:
        return self.too_long and (self.source_duration or 0) <= MAX_SPEEDUP_SOURCE


def _even(v: int) -> int:
    return max(2, v - v % 2)


def compute_layout(src_w: int, src_h: int, opts: EditOptions, even: bool = False) -> Layout:
    s = opts.size
    fix = _even if even else (lambda v: max(1, v))

    if opts.shape in SQUARE_SHAPES:
        return Layout((s, s), (fix(s), fix(s)), (0, 0), True)

    k = s / max(src_w, src_h)
    cw, ch = fix(round(src_w * k)), fix(round(src_h * k))
    if src_w >= src_h:
        cw = fix(s)
    else:
        ch = fix(s)

    if opts.shape == "fit":  # the whole picture, centred on a transparent square
        return Layout((s, s), (cw, ch), ((s - cw) // 2, (s - ch) // 2), False)
    # "original" keeps the proportions; the long side is exactly `s`, as Telegram requires
    return Layout((cw, ch), (cw, ch), (0, 0), False)


def shape_mask(size: tuple[int, int], shape: str) -> Image.Image:
    """Anti-aliased alpha mask for the content box."""
    w, h = size
    if shape not in ("circle", "rounded"):
        return Image.new("L", size, 255)
    ss = 4
    big = Image.new("L", (w * ss, h * ss), 0)
    draw = ImageDraw.Draw(big)
    if shape == "circle":
        draw.ellipse((0, 0, w * ss - 1, h * ss - 1), fill=255)
    else:
        draw.rounded_rectangle((0, 0, w * ss - 1, h * ss - 1), radius=int(min(w, h) * ss * 0.18), fill=255)
    return big.resize(size, Image.Resampling.LANCZOS)


def aspect_label(w: int, h: int) -> str:
    """Return the exact ratio when simple, otherwise the closest familiar one (≈3:2)."""
    g = gcd(w, h) or 1
    a, b = w // g, h // g
    if max(a, b) <= 21:
        return f"{a}:{b}"
    r = w / h
    for x, y in COMMON_RATIOS + [(y, x) for x, y in COMMON_RATIOS]:
        if abs(r - x / y) / (x / y) < 0.02:
            return f"≈{x}:{y}"
    return f"{r:.2f}:1"


def _open_image(data: bytes) -> Image.Image:
    try:
        im = Image.open(io.BytesIO(data))
    except Image.DecompressionBombError as exc:
        raise ConversionError("this image is too large. send a smaller one") from exc
    except (OSError, ValueError) as exc:
        raise ConversionError("i couldn't open this image") from exc
    # checked on the header, before decoding allocates memory
    if im.width * im.height > MAX_PIXELS:
        raise ConversionError("this image is too large. send a smaller one")
    try:
        return ImageOps.exif_transpose(im).convert("RGBA")
    except (OSError, ValueError) as exc:
        raise ConversionError("i couldn't open this image") from exc


ALPHA_FLOOR = 8  # alpha at or below this is "nothing there" (lossy WEBP leaves faint noise)


def visible_box(im: Image.Image) -> tuple[int, int, int, int]:
    """The part of an RGBA image that isn't transparent margin; the whole image if it's all clear."""
    box = im.getchannel("A").point(lambda a: 255 if a > ALPHA_FLOOR else 0).getbbox()
    return box or (0, 0, im.width, im.height)


def visible_size(data: bytes) -> tuple[int, int]:
    """Size of what a still sticker actually shows: Telegram doesn't draw transparent margins."""
    left, top, right, bottom = visible_box(_open_image(data))
    return right - left, bottom - top


def looks_square(width: int, height: int) -> bool:
    return abs(width - height) <= 0.02 * max(width, height)  # a few pixels of anti-aliasing aside


def sticker_as_png(data: bytes) -> bytes:
    """A still sticker (WEBP) as PNG, which any app or gallery can save."""
    buf = io.BytesIO()
    _open_image(data).save(buf, "PNG")
    return buf.getvalue()


def has_transparency(data: bytes) -> bool:
    """Tell whether an image actually uses its alpha channel."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.width * im.height > MAX_PIXELS:
                return False
            if "A" not in im.getbands() and "transparency" not in im.info:
                return False
            return im.convert("RGBA").getchannel("A").getextrema()[0] < 250
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def render_static(data: bytes, opts: EditOptions) -> RenderResult:
    src = _open_image(data)
    # transparent margins carry nothing: without them "square" fills the square instead of keeping a
    # padded strip, and a padded sticker can be made square at all
    src = src.crop(visible_box(src))

    lay = compute_layout(src.width, src.height, opts)
    if lay.square_crop:
        content = ImageOps.fit(src, lay.content, Image.Resampling.LANCZOS)
    else:
        content = src.resize(lay.content, Image.Resampling.LANCZOS)

    mask = shape_mask(lay.content, opts.shape)
    content.putalpha(ImageChops.multiply(content.getchannel("A"), mask))

    canvas = Image.new("RGBA", lay.canvas, (0, 0, 0, 0))
    # alpha_composite, not paste(mask=content): pasting with itself as the mask applies alpha twice
    canvas.alpha_composite(content, lay.offset)
    return RenderResult(_encode_webp(canvas), canvas.width, canvas.height, source_size=src.size)


def render_cover(data: bytes) -> bytes:
    """A pack cover: Telegram wants a 100x100 static image of at most 128 KB."""
    img = ImageOps.fit(_open_image(data), (100, 100), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "WEBP", quality=90)
    return buf.getvalue()


def animated_source(data: bytes) -> bytes | None:
    """For an animated image file, the animation in a form any ffmpeg reads; None for a still image.

    GIF and APNG go as they are. Animated WEBP is repacked as APNG, because older ffmpeg builds
    (e.g. the ones in Linux distributions) can't decode it.
    """
    try:
        with Image.open(io.BytesIO(data)) as im:
            n = getattr(im, "n_frames", 1)
            if n < 2:
                return None
            if n * im.width * im.height > MAX_PIXELS:
                raise ConversionError("this animation is too long or too large. send a shorter one")
            if im.format in ("GIF", "PNG"):
                return data
            frames, durations = [], []
            for frame in ImageSequence.Iterator(im):
                frames.append(frame.convert("RGBA"))
                durations.append(frame.info.get("duration") or 100)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    buf = io.BytesIO()
    frames[0].save(buf, "PNG", save_all=True, append_images=frames[1:], duration=durations, loop=0)
    return buf.getvalue()


async def render_cover_video(data: bytes) -> bytes:
    """A cover for a pack of video stickers: Telegram wants a 100x100 WEBM of at most 32 KB."""
    with tempfile.TemporaryDirectory(prefix="cover_") as tmp:
        still, out = Path(tmp) / "cover.png", Path(tmp) / "cover.webm"
        ImageOps.fit(_open_image(data), (100, 100), Image.Resampling.LANCZOS).save(still)
        code, err = await _run(
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-loop", "1", "-framerate", "1",
            "-i", str(still), "-t", "1", "-an", "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
            "-crf", "40", "-b:v", "0", str(out),
        )  # fmt: skip
        if code != 0:
            logger.warning("ffmpeg cover failed with code %s: %s", code, err.strip()[-500:])
            raise ConversionError("i couldn't make a cover from this picture")
        return out.read_bytes()


def _encode_webp(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "WEBP", lossless=True, method=6)
    if buf.tell() <= STATIC_LIMIT:
        return buf.getvalue()
    for quality in (92, 85, 75, 60, 45):
        buf = io.BytesIO()
        img.save(buf, "WEBP", quality=quality, method=6)
        if buf.tell() <= STATIC_LIMIT:
            return buf.getvalue()
    raise ConversionError("this image is too detailed to fit into 512 kb")


async def _run(*args: str, limit: float = FFMPEG_TIMEOUT) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), limit)
    except TimeoutError:
        raise ConversionError("the conversion took too long") from None
    finally:
        # also runs on task cancellation, so ffmpeg never outlives its request
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode or 0, err.decode(errors="replace")


async def probe_video(path: Path) -> MediaInfo:
    _, err = await _run(FFMPEG, "-hide_banner", "-i", str(path))
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err)
    if not m:
        raise ConversionError("i couldn't read this video or gif")
    w, h = int(m.group(1)), int(m.group(2))
    rot = re.search(r"rotation of (-?\d+(?:\.\d+)?)", err) or re.search(r"rotate\s*:\s*(-?\d+)", err)
    if rot and abs(round(float(rot.group(1)))) % 180 == 90:
        w, h = h, w
    d = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", err)
    duration = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3)) if d else None
    codec = re.search(r"Video: (\w+)", err)
    return MediaInfo(w, h, duration, codec.group(1) if codec else "")


async def single_frame(data: bytes) -> bytes | None:
    """A video that is really one picture (a one-frame GIF or video sticker), as a PNG; else None."""
    with tempfile.TemporaryDirectory(prefix="one_") as tmp:
        src, out = Path(tmp) / "src.bin", Path(tmp) / "frame.png"
        src.write_bytes(data)
        info = await probe_video(src)
        # copying packets counts frames without decoding them
        _, err = await _run(
            FFMPEG, "-hide_banner", "-i", str(src), "-map", "0:v:0", "-c", "copy", "-f", "null", "-"
        )
        counts = re.findall(r"frame=\s*(\d+)", err)
        if not counts or int(counts[-1]) != 1:
            return None
        decoder = ["-c:v", "libvpx-vp9"] if info.codec == "vp9" else []  # keeps alpha
        await _run(FFMPEG, "-hide_banner", "-y", *decoder, "-i", str(src), "-frames:v", "1", str(out))
        return out.read_bytes() if out.exists() else None


async def render_video(data: bytes, opts: EditOptions) -> RenderResult:
    with tempfile.TemporaryDirectory(prefix="stk_") as tmp:
        tmpd = Path(tmp)
        src = tmpd / "src.bin"
        src.write_bytes(data)
        info = await probe_video(src)
        lay = compute_layout(info.width, info.height, opts, even=True)

        # still overlays drawn with Pillow: the shape mask and the transparent canvas behind it
        mask_path, bg_path = tmpd / "mask.png", tmpd / "bg.png"
        shape_mask(lay.content, opts.shape).save(mask_path)
        Image.new("RGBA", lay.canvas, (0, 0, 0, 0)).save(bg_path)

        speed = 1.0
        out_dur = MAX_SECONDS
        if info.duration:
            if info.duration > MAX_SECONDS and opts.speed_up and info.duration <= MAX_SPEEDUP_SOURCE:
                speed = info.duration / MAX_SECONDS
            out_dur = min(MAX_SECONDS, info.duration / speed)

        cw, ch = lay.content
        chain = []
        if speed != 1.0:
            chain.append(f"setpts=PTS/{speed:.4f}")
        chain.append(f"fps={FPS}")
        if lay.square_crop:
            chain.append(f"scale={cw}:{ch}:force_original_aspect_ratio=increase,crop={cw}:{ch}")
        else:
            chain.append(f"scale={cw}:{ch}")
        chain += ["setsar=1", "format=rgba"]
        ox, oy = lay.offset
        graph = (
            f"[0:v]{','.join(chain)}[v];"
            f"[1:v]format=gray,scale={cw}:{ch}[m];"
            # alphamerge would replace the source's own alpha, so multiply it with the shape mask first
            f"[v]split[rgb][src];"
            f"[src]alphaextract[a];"
            f"[a][m]blend=all_mode=multiply:shortest=1[am];"
            f"[rgb][am]alphamerge[fg];"
            f"[2:v]format=rgba[bg];"
            f"[bg][fg]overlay={ox}:{oy}:shortest=1:format=auto"
        )
        # ffmpeg's native VP9 decoder drops alpha, libvpx keeps it
        decoder = ["-c:v", "libvpx-vp9"] if info.codec == "vp9" else []
        still = ["-loop", "1", "-framerate", str(FPS), "-i"]
        inputs = [*decoder, "-i", str(src), *still, str(mask_path), *still, str(bg_path)]
        graph += ",format=yuva420p[out]"

        out = tmpd / "out.webm"
        base = [
            FFMPEG,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            *inputs,
            "-filter_complex",
            graph,
            "-map",
            "[out]",
            "-an",
            "-t",
            f"{out_dur:.2f}",
            "-c:v",
            "libvpx-vp9",
            "-pix_fmt",
            "yuva420p",
            "-deadline",
            "good",
            "-cpu-used",
            "4",
            "-row-mt",
            "1",
        ]
        attempts: list[list[str]] = [["-crf", str(c), "-b:v", "0"] for c in (30, 36, 42, 50, 58)]
        kbps = int(VIDEO_LIMIT * 8 / 1000 / max(out_dur, 0.5) * 0.85)
        attempts.append(["-crf", "63", "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps}k"])

        for extra in attempts:
            code, err = await _run(*base, *extra, str(out))
            if code != 0:
                # stderr holds temp paths and ffmpeg internals, so it goes to the log only
                logger.warning("ffmpeg failed with code %s: %s", code, err.strip()[-500:])
                raise ConversionError("i couldn't convert this video")
            if out.stat().st_size <= VIDEO_LIMIT:
                return RenderResult(
                    out.read_bytes(),
                    *lay.canvas,
                    source_size=(info.width, info.height),
                    # GIF and APNG report no duration up front, so read it from the finished file
                    duration=(await probe_video(out)).duration or out_dur,
                    source_duration=info.duration,
                )
        raise ConversionError("this video won't fit into 256 kb. try a shorter or calmer clip")
