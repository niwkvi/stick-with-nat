FROM python:3.12-slim

# system ffmpeg with VP9 and alpha support
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 1000 bot \
 && mkdir /data && chown bot /data

ENV PYTHONUNBUFFERED=1 \
    IMAGEIO_FFMPEG_EXE=/usr/bin/ffmpeg \
    DB_PATH=/data/stickers.db

WORKDIR /app
# pinned versions from the workspace lockfile, then the package itself
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml README.md ./
COPY src ./src
# a relative DB_PATH (as in .env.example) resolves to /app/data, so the bot must be able to write there
RUN pip install --no-cache-dir --no-deps . \
 && mkdir /app/data && chown bot /app/data

USER bot
VOLUME ["/data"]
CMD ["stickers-bot"]
