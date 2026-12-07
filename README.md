# STT Vault

Private speech-to-text vault for speaker-aware transcripts.

STT Vault combines:

- ONNX-based speaker diarization (Silero sequence VAD + CAM++ embeddings)
- OpenAI audio transcription
- Persistent speaker identity matching by centroid similarity, anchored by the speakers you confirm
- A single-port web UI and API
- Export formats for JSON, Whisper-like JSON, AI-readable text, SRT, VTT, RTTM, and Hyperaudio-style HTML

## Quick Start

Use the published CPU image for normal deployment:

```sh
mkdir -p ./data
docker compose pull
docker compose up -d
```

Open `http://localhost:8080`.

The `latest` and `cpu` tags are CPU-only. They do not include NVIDIA CUDA libraries.

For an NVIDIA host with the NVIDIA Container Toolkit installed, run the separate GPU image:

```sh
docker compose -f docker-compose.yml -f docker-compose.gpu.yml pull
docker compose -f docker-compose.yml -f docker-compose.gpu.yml up -d
```

The GPU override uses the `gpu` image tag, exposes all host GPUs, and sets `SENKO_DEVICE=cuda`.

For a private GitHub package, log in to GHCR before pulling:

```sh
gh auth token | docker login ghcr.io -u USERNAME --password-stdin
```

The compose file mounts an inline Docker Compose `config` as `/app/.env`; no host `.env` or separate config file is required. Edit the `stt_vault_environment` config content in `docker-compose.yml` for deployment. `OPENAI_API_KEY` is required for transcription. Set `STT_HOST_DATA_DIR` to choose the host data directory and `APP_PORT` to choose the published port:

```sh
STT_HOST_DATA_DIR=/srv/stt-vault APP_PORT=8080 docker compose up -d
```

For local image builds, use the build override:

```sh
docker compose -f docker-compose.yml -f docker-compose.build.yml up --build
```

Build and start the GPU target locally with:

```sh
STT_BUILD_TARGET=gpu docker compose \
  -f docker-compose.yml \
  -f docker-compose.gpu.yml \
  -f docker-compose.build.yml up --build
```

## Configuration

Required:

- `STT_DATA_DIR`: persistent media and export directory
- `STT_DB_PATH`: SQLite database path
- `OPENAI_API_KEY`: OpenAI-compatible API key
- `OPENAI_BASE_URL`: OpenAI-compatible API base URL
- `OPENAI_TRANSCRIBE_MODEL`: transcription model, for example `gpt-4o-transcribe`

Important optional settings:

- `OPENAI_TRANSCRIBE_PROMPT`: prompt sent to supported transcription models
- `OPENAI_CONCURRENCY`: concurrent transcription requests
- `DIARIZATION_CONCURRENCY`: concurrent local diarization jobs, usually `1` on CPU
- `DIARIZER_IDLE_TIMEOUT_SECONDS`: unload the in-process ONNX diarizer after idle time
- `DIARIZATION_MODELS_DIR`: directory containing pre-verified `silero_vad_16k_sequence.onnx` and `3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx` models (set to `/app/models` in container builds; falls back to `${XDG_CACHE_HOME}/stt-vault/models` when unset)
- `SENKO_DEVICE`: execution device for speaker embedding inference (`auto`, `cpu`, or `cuda`; setting name kept for backwards compatibility)
- `CLUSTERING_MAX_MEMORY_MB`: peak memory for speaker clustering (default `512`, about 5,600
  embedding windows). Longer recordings are clustered in consecutive chunks that fit, then merged
- `SPEAKER_SIMILARITY_THRESHOLD`: similarity threshold for speaker identity matching. Once you have
  labelled speakers in several recordings, `GET /api/speakers/threshold-calibration` reports how
  well the current value separates them and suggests one
- `ADMIN_PASSWORD`: password accepted only by `POST /api/auth/token`
- `JWT_SECRET`: required signing secret for application-issued JWT access tokens
- `JWT_ISSUER`, `JWT_AUDIENCE`: JWT validation claims, with defaults suitable for this application
- `JWT_ACCESS_TOKEN_MINUTES`: access token lifetime in minutes. The default `0` issues a
  non-expiring token; use a positive value to issue tokens with a finite lifetime.

All protected API endpoints require `Authorization: Bearer <access-token>`. Obtain an
access token through `POST /api/auth/token` with the configured administrator password.

## Runtime Checks

```sh
docker compose ps
curl -fsS http://localhost:${APP_PORT:-8080}/api/health
```

Inspect operational failures through the structured container logs and the persisted event history:

```sh
docker compose logs --tail=200 stt-vault
docker compose exec stt-vault python -c 'import os, sqlite3; connection = sqlite3.connect(os.environ["STT_DB_PATH"]); print(*connection.execute("SELECT level, stage, message, created_at FROM job_events ORDER BY id DESC LIMIT 50"), sep="\\n")'
```

Log records include stable `event_name` values such as `media.stream_failed`, `asset_id`, `job_id`,
process return codes, and bounded diagnostics. Credentials and filesystem paths are redacted. The API
and database retain only categorized user-facing failures.

## Development

```sh
uv venv --python 3.13 .venv
uv sync --extra cpu --extra dev
cd web
pnpm install
pnpm build
cd ..
uv run uvicorn stt_vault.core.app:create_app --factory --reload
```

The frontend build is copied into `src/stt_vault/static` by Docker. During local development, run `pnpm build` in `web/` and copy `web/build` to `src/stt_vault/static`, or run SvelteKit separately.

Run the repository checks with:

```sh
uv run --extra dev ruff format --check .
uv run --extra dev ruff check .
uv run --extra cpu --extra dev pytest -q
pnpm --dir web format
pnpm --dir web lint
pnpm --dir web test
pnpm --dir web build
```

The backend does not currently configure a static type checker. Ruff formatting and linting plus the
backend test suite are the configured backend quality checks.

## Architecture

### Internal navigation

- [Application and routes](src/stt_vault/core/app/__init__.py)
- [Worker orchestration](src/stt_vault/workers/worker.py)
- [Worker stage boundaries](src/stt_vault/workers/worker_media.py), [transcription](src/stt_vault/workers/worker_transcription.py), [exports](src/stt_vault/workers/worker_exports.py), [completion](src/stt_vault/workers/worker_completion.py), [failure handling](src/stt_vault/workers/worker_failure.py), [worker models](src/stt_vault/workers/worker_models.py), and [temporary workspace](src/stt_vault/workers/worker_workspace.py)
- [Persistence](src/stt_vault/persistence/), [processing](src/stt_vault/processing/), and [services](src/stt_vault/services/)
- [Frontend routes](web/src/routes/) and [API wrappers](web/src/lib/api/)

- `src/stt_vault/core/app/__init__.py` composes the FastAPI application, configures its lifecycle, and registers route groups from `src/stt_vault/routes/`. `src/stt_vault/core/` owns settings, logging, diagnostics, shared types, authentication, and API request/response models. Route modules own HTTP parsing and response contracts.
- `src/stt_vault/workers/worker.py` claims leased jobs and coordinates processing. Its data flow is `assets/jobs` in SQLite -> media conversion and diarization -> persisted transcript chunks -> transcript and visual exports -> completion state -> optional summary and speaker-name updates. `src/stt_vault/workers/worker_media.py`, `src/stt_vault/workers/worker_transcription.py`, `src/stt_vault/workers/worker_exports.py`, `src/stt_vault/workers/worker_completion.py`, `src/stt_vault/workers/worker_failure.py`, and `src/stt_vault/workers/worker_models.py` own stage behavior, shared worker types, and failure handling. `src/stt_vault/workers/worker_workspace.py` manages temporary processing directories; `src/stt_vault/persistence/workspace/worker_repository.py` owns worker repository access.
- `src/stt_vault/persistence/` owns SQLite connection, schema, and repositories. `src/stt_vault/processing/` owns media, diarization, transcription, visual detection, export rendering, summary, and content analysis. `src/stt_vault/services/` owns upload-session coordination, media-stream process handling, and speaker operations. `web/src/lib/api/endpoints.ts` owns ordinary frontend endpoint wrappers; `web/src/lib/api/uploads.ts` owns upload-session and chunk transfer behavior.
- `web/src/routes/` contains SvelteKit pages. The asset-detail page composes media, transcript, foldout, summary, and speaker components; playback navigation is isolated in its controller. Shared API types and UI utilities are in `web/src/lib/`.

## Notes

Speaker diarization runs natively on ONNX Runtime inside `src/stt_vault/processing/diarization/` without PyTorch, Senko, or scikit-learn. `DiarizerManager` keeps one warm `OnnxDiarizer` instance per worker process: Silero v6.3 sequence VAD splits long audio across CPU cores, 80-bin Kaldi Fbank features are computed once per VAD speech region with NumPy's FFT and sliced into windows that stay inside their region, CAM++ speaker embeddings run through ONNX Runtime in batches of equal-length windows (no padding) with trailing-ReLU normalization to stay compatible with existing 192-d speaker centroids, and speaker clustering uses LAPACK's subset eigensolver (`ChunkedSpectralClustering` within `CLUSTERING_MAX_MEMORY_MB`) with NumPy K-Means++. Video slide-change detection decodes only keyframes when they are about as dense as the sampling interval, and otherwise decodes every reference frame so slide changes keep their sampling precision.
