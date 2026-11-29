"""The web server: status page, and the webhook that only accepts Telegram's secret."""

from __future__ import annotations

import asyncio

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Message
from aiohttp.test_utils import TestClient, TestServer

from stickers_bot import WEBHOOK_PATH, prepare_polling, web_app, webhook_secret

TOKEN = "123456:TEST-token"
UPDATE = {
    "update_id": 1,
    "message": {
        "message_id": 1,
        "date": 0,
        "chat": {"id": 7, "type": "private"},
        "from": {"id": 7, "is_bot": False, "first_name": "Nat"},
        "text": "hi",
    },
}


def test_status_page_and_webhook() -> None:
    async def scenario() -> None:
        dp = Dispatcher()
        seen: list[str] = []

        @dp.message()
        async def remember(message: Message) -> None:
            seen.append(message.text or "")

        async with Bot(TOKEN) as bot, TestClient(TestServer(web_app(dp, bot))) as client:
            page = await client.get("/")
            assert page.status == 200
            assert "running" in await page.text()

            stranger = await client.post(WEBHOOK_PATH, json=UPDATE)
            assert stranger.status == 401
            wrong = await client.post(
                WEBHOOK_PATH, json=UPDATE, headers={"X-Telegram-Bot-Api-Secret-Token": "guess"}
            )
            assert wrong.status == 401

            telegram = await client.post(
                WEBHOOK_PATH, json=UPDATE, headers={"X-Telegram-Bot-Api-Secret-Token": webhook_secret(TOKEN)}
            )
            assert telegram.status == 200
            for _ in range(50):  # the update is handled in the background
                if seen:
                    break
                await asyncio.sleep(0.01)
            assert seen == ["hi"]

    asyncio.run(scenario())


def test_polling_does_not_take_a_webhook_away() -> None:
    from aiogram.types import WebhookInfo

    class StubBot:
        def __init__(self, url: str) -> None:
            self.url, self.cleared = url, False

        async def get_webhook_info(self) -> WebhookInfo:
            return WebhookInfo(url=self.url, has_custom_certificate=False, pending_update_count=0)

        async def delete_webhook(self) -> None:
            self.cleared = True

    async def scenario() -> None:
        free = StubBot("")
        await prepare_polling(free, take_over=False)  # type: ignore[arg-type]
        assert free.cleared

        deployed = StubBot("https://stick.onrender.com/webhook")
        with pytest.raises(SystemExit, match=r"already served by a webhook at https://stick\.onrender\.com"):
            await prepare_polling(deployed, take_over=False)  # type: ignore[arg-type]
        assert not deployed.cleared  # the deployed bot keeps its updates

        await prepare_polling(deployed, take_over=True)  # type: ignore[arg-type]
        assert deployed.cleared

    asyncio.run(scenario())
