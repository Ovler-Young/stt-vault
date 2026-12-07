"""Pinned ONNX diarization model registry, verification, and cache resolution."""

from __future__ import annotations

import hashlib
import os
import shutil
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

DEFAULT_BAKED_MODELS_DIR = Path("/app/models")
_DOWNLOAD_TIMEOUT_SECONDS = 120
_HASH_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class ModelSpec:
    """Immutable ONNX model artifact with pinned download URL and SHA-256 checksum."""

    name: str
    filename: str
    url: str
    sha256: str


SILERO_VAD_MODEL = ModelSpec(
    name="silero_vad_sequence",
    filename="silero_vad_16k_sequence.onnx",
    url="https://raw.githubusercontent.com/snakers4/silero-vad/v6.3/src/silero_vad/data/silero_vad_16k_sequence.onnx",
    sha256="b8918bcf4e9e13870dd43a6eda22ab4faaa0afcb22b9c7cd6bc85900d30cffca",
)

CAMPPLUS_MODEL = ModelSpec(
    name="campplus_zh_en",
    filename="3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
    url="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
    sha256="53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
)

ALL_MODELS: tuple[ModelSpec, ...] = (SILERO_VAD_MODEL, CAMPPLUS_MODEL)


def default_cache_dir() -> Path:
    """Return the XDG-compliant local cache directory for diarization ONNX models."""
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache) if xdg_cache else (Path.home() / ".cache")
    return base / "stt-vault" / "models"


def sha256_file(path: Path) -> str:
    """Compute the lowercase hex SHA-256 digest of ``path`` in 1 MiB streaming chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _download_file(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "stt-vault/1.0"})
    with (
        urllib.request.urlopen(request, timeout=_DOWNLOAD_TIMEOUT_SECONDS) as response,
        destination.open("wb") as handle,
    ):
        shutil.copyfileobj(response, handle, length=_HASH_CHUNK_BYTES)


def _download_verified(
    spec: ModelSpec,
    target_path: Path,
    *,
    downloader: Callable[[str, Path], None],
) -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.parent / f".{spec.filename}.{os.getpid()}.{uuid4().hex}.tmp"
    try:
        downloader(spec.url, tmp_path)
        actual = sha256_file(tmp_path)
        if actual != spec.sha256:
            raise RuntimeError(
                f"Checksum mismatch for {spec.filename}: expected {spec.sha256}, got {actual}"
            )
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target_path


def _verify_existing(path: Path, spec: ModelSpec) -> Path:
    actual = sha256_file(path)
    if actual != spec.sha256:
        raise RuntimeError(
            f"Checksum mismatch for {spec.filename} at {path}: expected {spec.sha256}, got {actual}"
        )
    return path


def resolve_model_path(
    spec: ModelSpec,
    *,
    models_dir: Path | None = None,
    baked_models_dir: Path = DEFAULT_BAKED_MODELS_DIR,
    downloader: Callable[[str, Path], None] | None = None,
) -> Path:
    """Locate a verified ONNX model in ``models_dir``, ``baked_models_dir``, or local cache.

    When ``models_dir`` is explicitly supplied, missing models raise ``FileNotFoundError`` instead
    of implicitly downloading; use ``ensure_models`` to populate an explicit target directory.
    """
    if models_dir is not None:
        candidate = models_dir / spec.filename
        if not candidate.is_file():
            raise FileNotFoundError(
                f"Required diarization model {spec.filename} not found in {models_dir}"
            )
        return _verify_existing(candidate, spec)

    baked_candidate = baked_models_dir / spec.filename
    if baked_candidate.is_file():
        return _verify_existing(baked_candidate, spec)

    cache_path = default_cache_dir() / spec.filename
    if cache_path.is_file():
        return _verify_existing(cache_path, spec)

    return _download_verified(spec, cache_path, downloader=downloader or _download_file)


def ensure_models(
    target_dir: Path | None = None,
    *,
    downloader: Callable[[str, Path], None] | None = None,
) -> dict[str, Path]:
    """Ensure all pinned diarization ONNX models exist and match SHA-256 in ``target_dir``."""
    directory = target_dir if target_dir is not None else default_cache_dir()
    fetch = downloader or _download_file
    resolved: dict[str, Path] = {}
    for spec in ALL_MODELS:
        path = directory / spec.filename
        if path.is_file():
            resolved[spec.name] = _verify_existing(path, spec)
        else:
            resolved[spec.name] = _download_verified(spec, path, downloader=fetch)
    return resolved


__all__ = [
    "ALL_MODELS",
    "CAMPPLUS_MODEL",
    "DEFAULT_BAKED_MODELS_DIR",
    "ModelSpec",
    "SILERO_VAD_MODEL",
    "default_cache_dir",
    "ensure_models",
    "resolve_model_path",
    "sha256_file",
]
