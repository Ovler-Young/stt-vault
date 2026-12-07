# syntax=docker/dockerfile:1.7

FROM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a AS frontend
WORKDIR /app/web
ENV PNPM_HOME=/pnpm
ENV PATH=${PNPM_HOME}:${PATH}
RUN corepack enable && pnpm config set store-dir /pnpm/store
COPY web/package.json web/pnpm-lock.yaml* ./
COPY web/pnpm-workspace.yaml* ./
RUN --mount=type=cache,target=/pnpm/store pnpm install --frozen-lockfile
COPY web/ ./
RUN pnpm build

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS models
WORKDIR /app
COPY src/stt_vault/processing/diarization/models.py /tmp/models.py
RUN python -c 'import importlib.util, pathlib, sys; spec = importlib.util.spec_from_file_location("models", "/tmp/models.py"); mod = importlib.util.module_from_spec(spec); sys.modules["models"] = mod; spec.loader.exec_module(mod); mod.ensure_models(pathlib.Path("/app/models"))'

FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS backend-base
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV UV_SYSTEM_PYTHON=1
ENV UV_CACHE_DIR=/var/cache/uv
ENV XDG_CACHE_HOME=/data/cache
ENV HOME=/data
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv@sha256:eb2843a1e56fd9e30c7276ce1a52cba86e64c7b385f5e3279a0e08e02dd058fc /uv /usr/local/bin/uv

FROM backend-base AS backend-dependencies-cpu
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/var/cache/uv \
    uv export --locked --no-dev --extra cpu --no-emit-project -o requirements.txt \
    && uv pip install --system -r requirements.txt

FROM backend-base AS backend-dependencies-gpu
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/var/cache/uv \
    uv export --locked --no-dev --extra gpu --no-emit-project -o requirements.txt \
    && uv pip install --system -r requirements.txt

FROM backend-dependencies-cpu AS cpu
ENV DIARIZATION_MODELS_DIR=/app/models
COPY README.md ./
COPY src ./src
COPY --from=frontend /app/web/build ./src/stt_vault/static
COPY --from=models /app/models /app/models

RUN --mount=type=cache,target=/var/cache/uv uv pip install --system --no-deps .

EXPOSE 8080
CMD ["python", "-m", "stt_vault.core.app"]

FROM backend-dependencies-gpu AS gpu
ENV DIARIZATION_MODELS_DIR=/app/models
COPY README.md ./
COPY src ./src
COPY --from=frontend /app/web/build ./src/stt_vault/static
COPY --from=models /app/models /app/models

RUN --mount=type=cache,target=/var/cache/uv uv pip install --system --no-deps .

EXPOSE 8080
CMD ["python", "-m", "stt_vault.core.app"]

FROM cpu AS default
