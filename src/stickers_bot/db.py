"""Tiny SQLite store: which packs belong to which user.

Telegram has no "list my sticker sets" method, so the bot remembers the packs it created.
`kind` is "regular" now; "custom_emoji" is reserved for emoji packs later.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS packs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    user_id    INTEGER NOT NULL,
    title      TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'regular',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    shape      TEXT NOT NULL DEFAULT 'crop'
);
CREATE INDEX IF NOT EXISTS packs_user ON packs(user_id);
-- packs made outside this bot that a user saved by sending a sticker from them; read-only bookmarks
CREATE TABLE IF NOT EXISTS outside_packs (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name    TEXT NOT NULL,
    title   TEXT NOT NULL,
    UNIQUE (user_id, name)
);
"""


@dataclass
class Pack:
    id: int
    name: str
    user_id: int
    title: str
    kind: str
    shape: str = "crop"  # how stickers added in adding mode are shaped

    @property
    def link(self) -> str:
        prefix = "addemoji" if self.kind == "custom_emoji" else "addstickers"
        return f"https://t.me/{prefix}/{self.name}"


@dataclass
class OutsidePack:
    id: int
    name: str
    title: str

    @property
    def link(self) -> str:
        return f"https://t.me/addstickers/{self.name}"


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def init(self) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.executescript(SCHEMA)
            columns = {row[1] for row in await (await db.execute("PRAGMA table_info(packs)")).fetchall()}
            if "shape" not in columns:  # databases made before packs had a shape
                await db.execute("ALTER TABLE packs ADD COLUMN shape TEXT NOT NULL DEFAULT 'crop'")
            await db.commit()

    async def add_pack(self, name: str, user_id: int, title: str, kind: str = "regular") -> Pack:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT INTO packs (name, user_id, title, kind) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(name) DO UPDATE SET user_id = excluded.user_id, title = excluded.title",
                (name, user_id, title, kind),
            )
            await db.commit()
        pack = await self.get_pack(name, user_id)
        assert pack is not None
        return pack

    async def get_pack_by_id(self, pack_id: int, user_id: int) -> Pack | None:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT id, name, user_id, title, kind, shape FROM packs WHERE id = ? AND user_id = ?",
                (pack_id, user_id),
            )
            row = await cur.fetchone()
        return Pack(*row) if row else None

    async def get_pack(self, name: str, user_id: int) -> Pack | None:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT id, name, user_id, title, kind, shape FROM packs WHERE name = ? AND user_id = ?",
                (name, user_id),
            )
            row = await cur.fetchone()
        return Pack(*row) if row else None

    async def list_packs(self, user_id: int, kind: str | None = None) -> list[Pack]:
        query = "SELECT id, name, user_id, title, kind, shape FROM packs WHERE user_id = ?"
        args: tuple = (user_id,)
        if kind:
            query += " AND kind = ?"
            args += (kind,)
        query += " ORDER BY id DESC"
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(query, args)
            rows = await cur.fetchall()
        return [Pack(*r) for r in rows]

    async def move_pack(self, pack_id: int, new_name: str) -> None:
        """Point a pack at its new set; the id stays, so buttons and bookmarks keep working."""
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE packs SET name = ? WHERE id = ?", (new_name, pack_id))
            await db.commit()

    async def set_shape(self, pack_id: int, shape: str) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE packs SET shape = ? WHERE id = ?", (shape, pack_id))
            await db.commit()

    async def rename_pack(self, name: str, title: str) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("UPDATE packs SET title = ? WHERE name = ?", (title, name))
            await db.commit()

    async def delete_pack(self, name: str) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM packs WHERE name = ?", (name,))
            await db.commit()

    async def save_outside(self, user_id: int, name: str, title: str) -> OutsidePack:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT INTO outside_packs (user_id, name, title) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, name) DO UPDATE SET title = excluded.title",
                (user_id, name, title),
            )
            await db.commit()
            cur = await db.execute(
                "SELECT id, name, title FROM outside_packs WHERE user_id = ? AND name = ?", (user_id, name)
            )
            row = await cur.fetchone()
        assert row is not None
        return OutsidePack(*row)

    async def get_outside(self, outside_id: int, user_id: int) -> OutsidePack | None:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT id, name, title FROM outside_packs WHERE id = ? AND user_id = ?",
                (outside_id, user_id),
            )
            row = await cur.fetchone()
        return OutsidePack(*row) if row else None

    async def list_outside(self, user_id: int) -> list[OutsidePack]:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "SELECT id, name, title FROM outside_packs WHERE user_id = ? ORDER BY id DESC", (user_id,)
            )
            rows = await cur.fetchall()
        return [OutsidePack(*r) for r in rows]

    async def forget_outside(self, outside_id: int, user_id: int) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM outside_packs WHERE id = ? AND user_id = ?", (outside_id, user_id))
            await db.commit()

    async def forget_outside_named(self, user_id: int, name: str) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("DELETE FROM outside_packs WHERE user_id = ? AND name = ?", (user_id, name))
            await db.commit()
