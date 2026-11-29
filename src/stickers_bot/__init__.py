"""Stick with Nat: a Telegram bot that turns photos, GIFs and videos into stickers."""

from __future__ import annotations

import asyncio
import hashlib
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, LinkPreviewOptions
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web

from .config import load_config
from .db import Database
from .drafts import DraftStore
from .handlers import common, elsewhere, packs, studio

COMMANDS = [
    BotCommand(command="start", description="Menu"),
    BotCommand(command="new", description="New pack"),
    BotCommand(command="packs", description="My packs"),
    BotCommand(command="help", description="How it works"),
    BotCommand(command="cancel", description="Never mind"),
]
# shown under the description picture (set in @BotFather), which already carries the name and tagline
DESCRIPTION = "\n\n".join(
    (
        "Square, fit or round. Create, edit and organise your packs",
        "Some things are better said with stickers",
    )
)
SHORT_DESCRIPTION = "Photos, GIFs and videos, turned into stickers"


async def setup_profile(bot: Bot) -> None:
    try:
        await bot.set_my_commands(COMMANDS)
        if (await bot.get_my_description()).description != DESCRIPTION:
            await bot.set_my_description(DESCRIPTION)
        if (await bot.get_my_short_description()).short_description != SHORT_DESCRIPTION:
            await bot.set_my_short_description(SHORT_DESCRIPTION)
    except TelegramAPIError as exc:  # profile setup is cosmetic and must not block startup
        logging.warning("Could not update bot profile: %s", exc)


def build_dispatcher(db: Database, drafts: DraftStore, admin_chat_id: int | None = None) -> Dispatcher:
    """Wire handlers and dependencies; routers are module-level, so call this once per process."""
    dp = Dispatcher(storage=MemoryStorage())
    dp["db"] = db
    dp["drafts"] = drafts
    dp["admin_chat_id"] = admin_chat_id
    # the bot is personal: in groups it would answer every photo anyone posts
    dp.message.filter(F.chat.type == ChatType.PRIVATE)
    dp.errors.register(common.on_error)
    # order matters: commands first, then state-specific flows, then generic fallbacks
    dp.include_routers(common.commands, packs.router, elsewhere.router, studio.router, common.router)
    return dp


WEBHOOK_PATH = "/webhook"


def webhook_secret(token: str) -> str:
    """Telegram sends it with every update, so the webhook ignores anyone else. Made from the token."""
    return hashlib.sha256(token.encode()).hexdigest()


def web_app(dp: Dispatcher, bot: Bot) -> web.Application:
    """The webhook, and a status page on / for uptime monitors."""

    async def page(_: web.Request) -> web.Response:
        return web.Response(text="Stick with Nat ♡ running")

    app = web.Application()
    app.router.add_get("/", page)
    # updates are handled in the background, so Telegram gets its answer at once
    SimpleRequestHandler(dp, bot, secret_token=webhook_secret(bot.token)).register(app, path=WEBHOOK_PATH)
    return app


async def prepare_polling(bot: Bot, take_over: bool) -> None:
    """Polling and a webhook can't coexist. A webhook that is set means the bot runs somewhere else,
    and polling here would take its updates away, so it is only cleared when asked to."""
    url = (await bot.get_webhook_info()).url
    if url and not take_over:
        raise SystemExit(
            f"This token is already served by a webhook at {url}. Polling here would take its updates "
            "away. Use a separate test bot for local runs, or set TAKE_OVER_WEBHOOK=1 to move the bot here."
        )
    await bot.delete_webhook()


async def serve(port: int, app: web.Application) -> web.AppRunner:
    """Some hosts only keep a service that answers HTTP on $PORT."""
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner


async def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = load_config()
    db = Database(config.database)
    await db.init()

    dp = build_dispatcher(db, DraftStore(config.max_parallel_jobs), config.admin_chat_id)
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
        if config.port and config.webhook_url:
            # Telegram posts every update to the bot's address; on a host that sleeps when idle
            # (Render's free plan) that also wakes it up. The webhook stays set while asleep
            runner = await serve(config.port, web_app(dp, bot))
            await bot.set_webhook(
                config.webhook_url + WEBHOOK_PATH,
                secret_token=webhook_secret(bot.token),
                allowed_updates=dp.resolve_used_update_types(),
            )
            logging.info("Taking updates by webhook at %s%s", config.webhook_url, WEBHOOK_PATH)
            try:
                await asyncio.Event().wait()  # serve until the process is stopped
            finally:
                await runner.cleanup()
            return
        await prepare_polling(bot, config.take_over_webhook)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


def main() -> None:
    asyncio.run(run())
