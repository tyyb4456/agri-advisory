# The app's packages, exactly as in uv.lock.
FROM ghcr.io/astral-sh/uv:0.12.5 AS uv

FROM python:3.12-slim AS packages
COPY --from=uv /uv /usr/local/bin/uv
# Outside /app, so the development setup can mount the project folder there.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev

FROM python:3.12-slim
# The app's user can write only its temp files and the beat schedule.
RUN useradd --system --uid 10001 --no-create-home app \
    && install -d -o app -g app /var/lib/celerybeat
COPY --from=packages /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1
WORKDIR /app
# Only these: a file nobody thought of can never get into the image.
COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app
USER app

# For the API. docker-compose.yml has other checks for the worker and beat.
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
