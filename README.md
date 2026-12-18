# Stick with Nat

A Telegram bot that turns photos, GIFs and videos into stickers and manages sticker packs.

In Telegram: [@stick_with_nat_bot](https://t.me/stick_with_nat_bot)

Built with aiogram, Pillow and ffmpeg.

## Features

- Still stickers from photos and video stickers from GIFs and videos
- Five shapes: square, fit, original, circle and rounded
- Packs: create, rename, reorder, set a cover, delete
- Stickers: emoji, keywords, new look, replace, download
- Copy someone else's sticker or recreate their whole pack
- Make a whole pack square in one go

## Run locally

```sh
cp .env.example .env    # put the token from @BotFather in BOT_TOKEN
uv run stickers-bot
```

## Deploy

```sh
docker build -t stickers-bot .
docker run -d --restart=always --env-file .env -v stickers-data:/data stickers-bot
```

Packs are stored in SQLite at `DB_PATH`. Without a persistent disk, set `DATABASE_URL` to a Postgres database. With a public address in `WEBHOOK_URL` and a `PORT`, the bot takes updates by webhook, so a message wakes a sleeping host, and shows a status page on `/` for uptime monitors. On Render both are set automatically. Otherwise the bot polls Telegram, and it won't start while the token has a webhook, so a local run can't take updates away from a deployed bot. Use a separate test bot for local runs. Set `ADMIN_CHAT_ID` to your Telegram user id to get unexpected errors in a chat. A systemd unit is in `deploy/`.

## Lint and tests

```sh
uvx pre-commit run --all-files    # ruff and file checks
uv run pytest -q
```

GitHub Actions runs both on every push.

## Author

- Natalya Inichkina
