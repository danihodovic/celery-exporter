# Stage 1: Build
FROM python:3.14-slim-bookworm AS builder

ENV PYTHONUNBUFFERED=1 \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_IN_PROJECT=1 \
    POETRY_VIRTUALENVS_CREATE=1 \
    POETRY_VIRTUALENVS_OPTIONS_NO_PIP=1 \
    POETRY_CACHE_DIR=/tmp/poetry_cache

WORKDIR /app/
COPY pyproject.toml poetry.lock /app/
RUN pip install --no-cache-dir poetry==2.5.3 && \
    poetry install --without dev --no-root && \
    rm -rf $POETRY_CACHE_DIR

# Stage 2: Runtime environment
FROM python:3.14-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/app/.venv \
    PATH="/app/.venv/bin:$PATH"

# Apply Debian security fixes that haven't reached the Python image yet.
RUN apt-get update -o APT::Update::Error-Mode=any && \
    DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends && \
    rm -rf /var/lib/apt/lists/* && \
    /usr/local/bin/python -m pip uninstall --yes pip && \
    adduser --disabled-login --comment "" --uid 1000 exporter

COPY --from=builder ${VIRTUAL_ENV} ${VIRTUAL_ENV}
COPY cli.py LICENSE.md /app/
COPY src/ /app/src/

EXPOSE 9808

USER 1000

ENTRYPOINT ["python", "/app/cli.py"]
