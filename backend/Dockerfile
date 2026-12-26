FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/app/data

WORKDIR /app

# 音声・動画の付加情報を消し、再生できる形かを確かめるために使います(外部のコマンドとして呼び出します)。
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# ビルド文脈はリポジトリのルート(compose.yaml の build.context)です。
COPY --from=ghcr.io/astral-sh/uv:0.13.12 /uv /bin/uv
COPY pyproject.toml uv.lock ./
ENV PATH="/app/.venv/bin:$PATH"
RUN uv sync --locked --no-dev --no-cache --no-python-downloads \
    && useradd --create-home --uid 10001 bot \
    && mkdir -p /app/data \
    && chown bot:bot /app/data

# コンテナ内の配置です(/app/main.py・/app/bot・/app/names.csv)。
COPY backend/src/main.py backend/src/names.csv ./
COPY backend/src/bot ./bot
# Discord の中でも見せる、利用者マニュアルと利用規約の正本です。.dockerignore で、この2ファイルだけ例外にしています。
COPY docs/user-manual.md docs/terms.md ./

# 非 root で実行します。書き込むのは、永続ボリューム(/app/data)と /tmp だけです。
USER bot

# health ファイル(毎分更新)が3分以上古ければ、異常とみなします。
HEALTHCHECK --interval=60s --timeout=10s --start-period=120s --retries=3 \
    CMD ["python", "-m", "bot.healthcheck"]

# discord.py は SIGINT で正常終了処理(通知の配信・DB を閉じる処理)を行います。
STOPSIGNAL SIGINT

CMD ["python", "main.py"]
