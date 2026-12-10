FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src/ src/
RUN uv sync --frozen --no-dev

ENV STELLENRADAR_DATA_DIR=/data \
    PATH=/app/.venv/bin:$PATH
EXPOSE 8000

CMD ["stellenradar", "serve", "--host", "0.0.0.0", "--port", "8000"]