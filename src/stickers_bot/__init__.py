"""Sticker Studio — a Telegram bot that turns media into sticker packs."""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, LinkPreviewOptions
from aiohttp import web

from .config import load_config
from .db import Database
from .drafts import DraftStore
from .handlers import common, elsewhere, packs, studio

COMMANDS = [
    BotCommand(command="start", description="menu"),
    BotCommand(command="new", description="new pack"),
    BotCommand(command="packs", description="my packs"),
    BotCommand(command="help", description="how it works"),
    BotCommand(command="cancel", description="never mind"),
]
# shown under the description picture (set in @BotFather), which already carries the name and tagline
DESCRIPTION = "\n\n".join(
    (
        "square, fit or round. create, edit and organise your packs",
        "some things are better said with stickers",
    )
)
SHORT_DESCRIPTION = "photos, gifs and videos, turned into stickers"


async def setup_profile(bot: Bot) -> None:
    try:
        await bot.set_my_commands(COMMANDS)
        if (await bot.get_my_description()).description != DESCRIPTION:
            await bot.set_my_description(DESCRIPTION)
        if (await bot.get_my_short_description()).short_description != SHORT_DESCRIPTION:
            await bot.set_my_short_description(SHORT_DESCRIPTION)
    except TelegramAPIError as exc:  # profile setup is cosmetic and must not block startup
        logging.warning("Could not update bot profile: %s", exc)


def build_dispatcher(db: Database, drafts: DraftStore) -> Dispatcher:
    """Wire handlers and dependencies; routers are module-level, so call this once per process."""
    dp = Dispatcher(storage=MemoryStorage())
    dp["db"] = db
    dp["drafts"] = drafts
    # the bot is personal: in groups it would answer every photo anyone posts
    dp.message.filter(F.chat.type == ChatType.PRIVATE)
    dp.errors.register(common.on_error)
    # order matters: commands first, then state-specific flows, then generic fallbacks
    dp.include_routers(common.commands, packs.router, elsewhere.router, studio.router, common.router)
    return dp


async def serve_health(port: int) -> web.AppRunner:
    """A one-page web server: some hosts only keep a service that answers HTTP on $PORT."""

    async def page(_: web.Request) -> web.Response:
        return web.Response(text="stick with nat ♡ running")

    app = web.Application()
    app.router.add_get("/", page)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config()
    db = Database(config.database)
    await db.init()

    dp = build_dispatcher(db, DraftStore(config.max_parallel_jobs))
    defaults = DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview=LinkPreviewOptions(is_disabled=True)
    )
    # the context manager closes the HTTP session even when startup fails
    async with Bot(config.bot_token, default=defaults) as bot:
        try:
            me = await bot.me()
        except TelegramUnauthorizedError:
            raise SystemExit("Telegram rejected BOT_TOKEN. Check the token from @BotFather.") from None
        logging.info("Running as @%s", me.username)
        await setup_profile(bot)
        # polling and a webhook can't coexist; clear one left over from an earlier deployment
        await bot.delete_webhook()
        health = await serve_health(config.port) if config.port else None
        try:
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        finally:
            if health:
                await health.cleanup()


def main() -> None:
    asyncio.run(run())
