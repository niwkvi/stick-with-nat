# stick with nat

A Telegram bot that turns photos, GIFs and videos into stickers and manages sticker packs. It is a plain bot, with no mini app. Built with aiogram 3.32 (Bot API 10.4), Pillow and ffmpeg.

## What it does

| You send | You get |
| --- | --- |
| Photo or image file (HEIC too) | Still sticker (WEBP, 512 px) |
| GIF, video, round video or animated image file | Video sticker (WEBM VP9, up to 3 s and 256 KB, 30 fps, transparency kept) |
| One of your stickers | Its size and whether it's square, plus: move, emoji, keywords, make square or change its look, replace, download as a file, delete |
| Someone else's sticker | Copy it as is, edit it first, download it, or add its whole pack |

**Making a sticker** takes three numbered steps; the third is skipped when the pack is already known.

1. **Look.** A live preview with five shapes: square (the default), fit (the whole picture on a transparent square), original (the source's proportions), circle and rounded. For a square source only square, circle and rounded are shown, since the others would look the same. Videos longer than 3 s can keep their first 3 s or be sped up (clips up to 30 s).
2. **Emoji.** Twelve quick picks, or any emoji typed in, up to 20.
3. **Pack.** An existing pack or a new one.

The finished sticker arrives as a reply to the photo it came from.

**Adding mode.** Every pack has a shape for new stickers (square by default). *add stickers* on a pack's card lets you send photos and videos one after another: each opens in the pack's shape, and only the emoji is asked, every time. The look can still be changed for a single sticker, or the photo skipped.

**Packs.** A new pack only asks for a title. Its link is the title plus five random characters, e.g. `tay_k3x9q_by_<bot>`; cyrillic titles are transliterated (`котокот` → `kotokot_…`). Packs can be renamed, reordered, given any picture as a cover (or the first sticker again), and deleted. Telegram can't change a link, so **new link** moves the stickers to a pack whose link comes from the current title and deletes the old one, unless some sticker couldn't be copied. **Make all square** converts every non-square sticker in place, by cropping or padding, then sends the changed ones back. `/packs` shows 8 packs per page.

**Packs made elsewhere.** Telegram doesn't let bots list a user's packs, and a bot may only edit packs it created. So `/packs` has two tabs:

- **made here:** packs the bot created, fully editable;
- **elsewhere:** read-only bookmarks, added with *add existing pack* by sending any sticker from the pack.

**Recreate here** copies an outside pack sticker by sticker into a new pack the bot can edit, offering to make non-square stickers square on the way. The original stays untouched, and the bookmark is removed afterwards. Each sticker keeps its first emoji; keywords don't carry over, because Telegram doesn't expose them.

Every step that waits for input has a **back** button that returns to where it started.

## Run locally

```bash
cp .env.example .env          # put your @BotFather token in BOT_TOKEN
uv run stickers-bot
```

Run only one instance per token: two instances polling at once conflict.

Before every commit (lint, formatting, tests):

```bash
uvx ruff check src tests && uvx ruff format --check src tests && uv run pytest -q
```

A system ffmpeg isn't needed locally, because `imageio-ffmpeg` bundles one with VP9.

## Deploy

The bot needs to stay on, have a persistent disk for `data/stickers.db`, and enough CPU for ffmpeg. `MAX_PARALLEL_JOBS` limits parallel conversions: 1 for a 1 GB machine, 3 for a larger one.

The pack list lives in SQLite at `DB_PATH`. On a host without a persistent disk, set `DATABASE_URL` to a Postgres database (Neon's free tier works) and the bot keeps it there instead.

If `PORT` is set, the bot also serves a one-line status page on it, for hosts that only run web services (e.g. Render).

### On a Linux server (Ubuntu)

```bash
sudo apt update && sudo apt install -y ffmpeg git
curl -LsSf https://astral.sh/uv/install.sh | sh
git clone <your repo> ~/stickers_bot && cd ~/stickers_bot
cp .env.example .env && nano .env            # BOT_TOKEN=...
uv venv && uv pip install -r requirements.txt && uv pip install --no-deps .
echo "IMAGEIO_FFMPEG_EXE=/usr/bin/ffmpeg" >> .env
sudo cp deploy/stickers-bot.service /etc/systemd/system/
sudo systemctl enable --now stickers-bot
journalctl -u stickers-bot -f                # logs
```

Copy `data/stickers.db` over as well to keep the list of packs.

### Or with Docker

```bash
docker build -t stickers-bot .
docker run -d --restart=always --env-file .env -v stickers-data:/data stickers-bot
```

`requirements.txt` holds versions pinned from the workspace lockfile. After changing dependencies, regenerate it from the workspace root:

```bash
uv export --package stickers-bot --no-dev --no-hashes --no-emit-workspace --frozen \
  -o telegram_bots/stickers_bot/requirements.txt
```

## Project layout

```text
src/stickers_bot/
  __init__.py      entry point, dispatcher wiring, bot profile (commands, description)
  config.py        settings from the environment or .env
  db.py            SQLite: the bot's packs and bookmarks to packs made elsewhere
  drafts.py        per-user drafts and the conversion concurrency limit
  media.py         image and video to sticker conversion
  service.py       sticker-set helpers, link names, error messages, pack copying
  states.py        conversation states
  ui.py            all texts, callback data and keyboards
  handlers/
    common.py      commands, menu, back, global error handler
    studio.py      media -> studio -> emoji -> pack -> upload
    packs.py       creating and managing the bot's packs and their stickers
    elsewhere.py   other people's stickers and packs made elsewhere
tests/
  test_flow.py     end-to-end: real dispatcher and handlers against a fake Telegram server
  test_media.py    conversion engine vs Telegram's sticker requirements
```

## Roadmap: emoji packs

Most of the groundwork is in place:

- `EditOptions.size=100` produces 100×100 custom emoji, still and video.
- The `packs.kind` column already accepts `custom_emoji`.
- `Pack.link` switches to `t.me/addemoji/…`.

What's left: a pack-type choice when creating a pack, `sticker_type="custom_emoji"` in `createNewStickerSet`, the 200-item limit, and `setCustomEmojiStickerSetThumbnail` for covers.
