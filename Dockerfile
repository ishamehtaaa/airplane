# Flight-deals watcher. Runs `deals watch`: scan + Telegram notify on a
# schedule, forever. Pair with a volume on /app/var (price history db).
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

WORKDIR /app

# Dependency layer first so code edits don't re-resolve the world
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY . .
RUN uv sync --frozen --no-dev

# Scan window is evaluated in local time — match the traveller, not UTC
ENV TZ=America/Vancouver

CMD ["uv", "run", "deals", "watch", "--serve", "8080"]
