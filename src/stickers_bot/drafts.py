"""In-memory sticker drafts, one per user, and the conversion worker."""

from __future__ import annotations

import asyncio
import itertools
import time
from dataclasses import dataclass, field

from .media import EditOptions, RenderResult, render_static, render_video

MAX_DRAFTS = 200
# sources are up to 20 MB each, so the byte budget is what keeps a small VM alive
MAX_DRAFT_BYTES = 300 * 1024 * 1024
# start from the clock, so buttons left from before a restart never match a new draft
_draft_ids = itertools.count(time.time_ns() // 1_000_000)


@dataclass(frozen=True)
class Target:
    """Where the finished sticker goes: added to a pack, or in place of one of its stickers."""

    pack_id: int
    replace: str | None = None  # file_id of the sticker being replaced
    emoji: str | None = None  # its emoji, kept by the replacement
    position: int = -1  # its place in the pack

    @property
    def is_replacement(self) -> bool:
        return self.replace is not None


@dataclass
class Draft:
    source: bytes = b""
    is_video: bool = False
    opts: EditOptions = field(default_factory=EditOptions)
    result: RenderResult | None = None
    # copy of an existing sticker: its file_id is reused, nothing is rendered
    copy_file_id: str | None = None
    copy_format: str = "static"
    emoji_hint: str | None = None  # the source sticker's emoji, offered first
    target: Target | None = None
    preview_msg_id: int | None = None
    editor_msg_id: int | None = None
    # the flow is look -> emoji -> pack; the pack step is skipped when it's already known
    pack_known: bool = False
    emojis: list[str] | None = None
    adding_title: str | None = None  # set in adding mode: the look step is skipped, the pack is known
    source_msg_id: int | None = None  # the user's photo, so the result can answer it
    # packs that refused this sticker (e.g. full), left out when offering others
    excluded_packs: set[int] = field(default_factory=set)
    # serializes renders and uploads, so double taps can't add a sticker twice
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # put into the emoji and pack buttons: a button left under an earlier sticker must not act on this one
    id: int = field(default_factory=lambda: next(_draft_ids))

    @property
    def is_copy(self) -> bool:
        return self.copy_file_id is not None

    @property
    def sticker_format(self) -> str:
        if self.is_copy:
            return self.copy_format
        return "video" if self.is_video else "static"

    @property
    def is_replacement(self) -> bool:
        return bool(self.target and self.target.is_replacement)

    @property
    def steps(self) -> int:
        return int(not self.is_copy) + 1 + int(not self.pack_known)

    @property
    def emoji_step(self) -> int:
        return int(not self.is_copy) + 1

    @property
    def filename(self) -> str:
        return "sticker.webm" if self.is_video else "sticker.webp"


class DraftStore:
    def __init__(self, max_parallel_jobs: int) -> None:
        self._drafts: dict[int, Draft] = {}
        # conversions in flight: a draft may only be stored by the latest one that wasn't cancelled
        self._pending: dict[int, int] = {}
        self._jobs = asyncio.Semaphore(max_parallel_jobs)

    def get(self, user_id: int) -> Draft | None:
        return self._drafts.get(user_id)

    def put(self, user_id: int, draft: Draft) -> None:
        self._drafts.pop(user_id, None)
        self._drafts[user_id] = draft
        # dicts keep insertion order, so the first key is the least recently created draft
        while len(self._drafts) > MAX_DRAFTS or self._total_bytes() > MAX_DRAFT_BYTES:
            del self._drafts[next(iter(self._drafts))]

    def _total_bytes(self) -> int:
        return sum(len(d.source) for d in self._drafts.values())

    def drop(self, user_id: int) -> None:
        self._drafts.pop(user_id, None)
        self._pending.pop(user_id, None)

    def begin(self, user_id: int) -> int:
        """Register a conversion; a later begin() or drop() makes this one stale."""
        token = next(_draft_ids)
        self._pending[user_id] = token
        return token

    def claim(self, user_id: int, token: int) -> bool:
        """True if this conversion is still the one the user is waiting for."""
        if self._pending.get(user_id) != token:
            return False
        del self._pending[user_id]
        return True

    async def convert(self, source: bytes, is_video: bool, opts: EditOptions) -> RenderResult:
        """Convert media with a global limit on parallel jobs, since ffmpeg is CPU-heavy."""
        async with self._jobs:
            if is_video:
                return await render_video(source, opts)
            return await asyncio.to_thread(render_static, source, opts)

    async def render(self, draft: Draft, opts: EditOptions | None = None) -> None:
        """Render the draft, committing `opts` only if conversion succeeds."""
        opts = opts or draft.opts
        draft.result = await self.convert(draft.source, draft.is_video, opts)
        draft.opts = opts
