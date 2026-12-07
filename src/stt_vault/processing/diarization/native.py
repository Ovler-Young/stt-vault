"""Native C++ ONNX diarization runner avoiding NumPy/SciPy in CPU runtime containers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from stt_vault.core.diagnostics.process import format_diagnostic_text
from stt_vault.core.models.records import SpeakerSegment

from .contracts import (
    DEFAULT_CLUSTERING_MAX_MEMORY_MB,
    AudioFormatError,
    ProviderCentroids,
    ProviderDiarizationPayload,
    ProviderTimingStats,
    VadSegment,
)
from .models import CAMPPLUS_MODEL, SILERO_VAD_MODEL, resolve_model_path

_BINARY_NAME = "stt-diarize"
_AUDIO_FORMAT_EXIT_CODE = 2


def resolve_native_diarizer_bin() -> Path | None:
    """Locate the native ``stt-diarize`` binary from ``DIARIZATION_BIN`` or ``PATH``."""
    configured = os.environ.get("DIARIZATION_BIN", "").strip()
    if configured:
        candidate = Path(configured)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
        return None
    discovered = shutil.which(_BINARY_NAME)
    return Path(discovered) if discovered else None


class NativeOnnxDiarizer:
    """Speaker diarizer delegating VAD, Fbank, CAM++, and clustering to ``stt-diarize``."""

    def __init__(
        self,
        *,
        device: str = "auto",
        clustering_max_memory_mb: float = DEFAULT_CLUSTERING_MAX_MEMORY_MB,
        models_dir: Path | None = None,
        binary_path: Path | None = None,
    ) -> None:
        resolved_bin = binary_path or resolve_native_diarizer_bin()
        if resolved_bin is None:
            raise FileNotFoundError(
                f"Native diarizer binary {_BINARY_NAME!r} is not configured or on PATH"
            )
        self.binary_path = resolved_bin
        self.device = device
        self.clustering_max_memory_mb = clustering_max_memory_mb
        self.models_dir = models_dir
        self.vad_model_path = resolve_model_path(SILERO_VAD_MODEL, models_dir=models_dir)
        self.campplus_model_path = resolve_model_path(CAMPPLUS_MODEL, models_dir=models_dir)

    def diarize(
        self, wav_path: str, *, generate_colors: bool = False
    ) -> ProviderDiarizationPayload | None:
        del generate_colors
        command: Sequence[str] = [
            str(self.binary_path),
            "--wav",
            wav_path,
            "--vad-model",
            str(self.vad_model_path),
            "--campplus-model",
            str(self.campplus_model_path),
            "--device",
            self.device,
            "--clustering-max-memory-mb",
            str(self.clustering_max_memory_mb),
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        if result.returncode == _AUDIO_FORMAT_EXIT_CODE:
            detail = format_diagnostic_text(result.stderr.strip())
            raise AudioFormatError(detail or "Audio file must be 16kHz mono 16-bit WAV format")
        if result.returncode != 0:
            detail = format_diagnostic_text(result.stderr.strip())
            raise RuntimeError(
                f"Native diarizer failed with exit code {result.returncode}: {detail}"
            )

        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise ValueError("Native diarizer returned a non-object JSON payload")
        if payload.get("empty"):
            return None

        raw_vad = payload.get("vad")
        vad: list[VadSegment] = (
            [(float(item[0]), float(item[1])) for item in raw_vad]
            if isinstance(raw_vad, list)
            else []
        )
        return {
            "raw_segments": cast(list[SpeakerSegment], payload.get("raw_segments", [])),
            "raw_speakers_detected": int(payload.get("raw_speakers_detected", 0)),
            "merged_speakers_detected": int(payload.get("merged_speakers_detected", 0)),
            "merged_segments": cast(list[SpeakerSegment], payload.get("merged_segments", [])),
            "speaker_centroids": cast(ProviderCentroids, payload.get("speaker_centroids", {})),
            "timing_stats": cast(ProviderTimingStats, payload.get("timing_stats", {})),
            "vad": vad,
        }


__all__ = ["NativeOnnxDiarizer", "resolve_native_diarizer_bin"]
