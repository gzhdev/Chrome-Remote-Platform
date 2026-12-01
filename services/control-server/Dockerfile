FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY packages/rbp-protocol /app/packages/rbp-protocol
COPY services/control-server /app/services/control-server

RUN uv pip install --system --no-cache /app/packages/rbp-protocol /app/services/control-server \
    && mkdir -p /var/lib/rbp/captures

EXPOSE 8000 8001

CMD ["rbp-api", "--host", "0.0.0.0", "--port", "8000"]
