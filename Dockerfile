FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.10.9 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src/ src/
RUN uv sync --frozen --no-dev

# Run unprivileged. HOME is writable for libraries that cache under ~ whatever uid the
# container is started with (docker-compose sets the uid via STELLENRADAR_UID).
RUN mkdir -p /data && chown 1000:1000 /data

ENV STELLENRADAR_DATA_DIR=/data \
    HOME=/tmp \
    PATH=/app/.venv/bin:$PATH
USER 1000:1000
EXPOSE 8000

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"

CMD ["stellenradar", "serve", "--host", "0.0.0.0", "--port", "8000"]
