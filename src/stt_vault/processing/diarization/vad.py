"""Block-level, multi-core Silero VAD for Senko's CPU path.

Senko's CPU VAD runs Silero's streaming model, which makes one model call per 32 ms frame from a
Python loop. silero-vad 6.3 ships a sequence ONNX export of the same network that processes up to
512 frames per call and yields bit-exact per-frame probabilities, which then go through the same
timestamp state machine.

That model is single-threaded, so recordings of at least two ``PARALLEL_CHUNK_SECONDS`` chunks are
also split across CPU cores. Each chunk starts from fresh LSTM state warmed up on the preceding
``WARMUP_SECONDS`` of audio. On a 64-minute meeting, probabilities only differed within the first
minute after each chunk boundary, changing 1-2 of 1019 speech segments; shorter recordings take
the exact single-stream path.
"""

import logging
import math
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512
PARALLEL_CHUNK_SECONDS = 300
WARMUP_SECONDS = 10
MAX_VAD_WORKERS = 8


class ParallelSequenceVad:
    """Drop-in for Silero's ``get_speech_timestamps`` that spreads long audio over CPU cores."""

    def __init__(
        self,
        load_model: Callable[[], Any],
        timestamps_from_probs: Callable[..., list[dict[str, Any]]],
        *,
        workers: int,
        chunk_seconds: float = PARALLEL_CHUNK_SECONDS,
        warmup_seconds: float = WARMUP_SECONDS,
    ) -> None:
        self.load_model = load_model
        self.timestamps_from_probs = timestamps_from_probs
        self.workers = workers
        self.chunk_frames = max(1, int(chunk_seconds * SAMPLE_RATE / FRAME_SAMPLES))
        self.warmup_frames = int(warmup_seconds * SAMPLE_RATE / FRAME_SAMPLES)
        self.models: list[Any] = []

    def __call__(self, audio: Any, model: Any, **options: Any) -> list[dict[str, Any]]:
        samples = _to_float32_mono(audio)
        probabilities = self.probabilities(samples, model)
        return self.timestamps_from_probs(
            probabilities.tolist(),
            sampling_rate=SAMPLE_RATE,
            audio_length_samples=samples.size,
            **options,
        )

    def probabilities(self, samples: np.ndarray, model: Any) -> np.ndarray:
        frames = math.ceil(samples.size / FRAME_SAMPLES)
        chunks = min(self.workers, frames // self.chunk_frames)
        if chunks < 2:
            return model.audio_forward(samples, sampling_rate=SAMPLE_RATE)

        while len(self.models) < chunks:  # one single-threaded ONNX session per worker
            self.models.append(model if not self.models else self.load_model())
        bounds = np.linspace(0, frames, chunks + 1).astype(int)

        def run(index: int) -> np.ndarray:
            first, last = int(bounds[index]), int(bounds[index + 1])
            start = max(0, first - self.warmup_frames)
            window = samples[start * FRAME_SAMPLES : last * FRAME_SAMPLES]
            probs = self.models[index].audio_forward(window, sampling_rate=SAMPLE_RATE)
            return probs[first - start : first - start + (last - first)]

        with ThreadPoolExecutor(max_workers=chunks, thread_name_prefix="stt-vault-vad") as pool:
            return np.concatenate(list(pool.map(run, range(chunks))))


def install_sequence_vad(diarizer: object, *, workers: int | None = None) -> bool:
    """Swap a Silero-based Senko diarizer onto Silero's sequence ONNX model in place."""
    if getattr(diarizer, "vad_model_type", None) != "silero":
        return False
    if not all(
        hasattr(diarizer, name) for name in ("vad_model_silero", "get_speech_timestamps_silero")
    ):
        _log_skipped("SenkoInterfaceChanged")
        return False

    try:
        from silero_vad import load_silero_vad
        from silero_vad.utils_vad import get_speech_timestamps_from_probs

        model = load_silero_vad(sequence=True)
    except Exception as error:  # older silero-vad or no onnxruntime: keep the streaming model
        _log_skipped(error.__class__.__name__)
        return False

    if workers is None:
        workers = min(MAX_VAD_WORKERS, os.cpu_count() or 1)
    diarizer.vad_model_silero = model
    diarizer.get_speech_timestamps_silero = ParallelSequenceVad(
        lambda: load_silero_vad(sequence=True),
        get_speech_timestamps_from_probs,
        workers=workers,
    )
    return True


def _to_float32_mono(audio: Any) -> np.ndarray:
    if hasattr(audio, "detach"):  # torch.Tensor, without importing torch
        audio = audio.detach().cpu().numpy()
    return np.ascontiguousarray(np.asarray(audio, dtype=np.float32).reshape(-1))


def _log_skipped(error_type: str) -> None:
    logger.warning(
        "Keeping Silero streaming VAD",
        extra={"event_name": "diarization.sequence_vad_skipped", "error_type": error_type},
    )


__all__ = ["ParallelSequenceVad", "install_sequence_vad"]
