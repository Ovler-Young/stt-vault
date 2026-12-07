"""Pure ONNX Runtime Silero sequence VAD split across CPU cores for long audio."""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np

from .contracts import VadSegment

SAMPLE_RATE = 16000
FRAME_SAMPLES = 512
CONTEXT_SAMPLES = 64
DEFAULT_MAX_FRAMES = 512
PARALLEL_CHUNK_SECONDS = 300
WARMUP_SECONDS = 10
MAX_VAD_WORKERS = 8
DEFAULT_VAD_THRESHOLD = 0.45
DEFAULT_MIN_SPEECH_DURATION_MS = 250
DEFAULT_MIN_SILENCE_DURATION_MS = 400
DEFAULT_SPEECH_PAD_MS = 80

_STATE_SHAPE = (1, 1, 128)


def _to_float32_mono(audio: Any) -> np.ndarray:
    arr = np.asarray(audio, dtype=np.float32)
    while arr.ndim > 1 and arr.shape[0] == 1:
        arr = arr[0]
    if arr.ndim > 1:
        raise ValueError("Audio must be 1-D mono PCM")
    return np.ascontiguousarray(arr.reshape(-1))


def frame_blocks(
    audio: np.ndarray,
    *,
    frame_samples: int = FRAME_SAMPLES,
    context_samples: int = CONTEXT_SAMPLES,
    max_frames: int = DEFAULT_MAX_FRAMES,
) -> Iterator[np.ndarray]:
    """Yield ``(block_frames, context_samples + frame_samples)`` blocks matching Silero v6.3."""
    if audio.size == 0:
        return
    frame_count = (audio.size + frame_samples - 1) // frame_samples
    previous_context = np.zeros(context_samples, dtype=np.float32)
    for first_frame in range(0, frame_count, max_frames):
        block_frames = min(max_frames, frame_count - first_frame)
        first_sample = first_frame * frame_samples
        samples = audio[
            first_sample : min(audio.size, (first_frame + block_frames) * frame_samples)
        ]
        frames = np.zeros((block_frames, frame_samples), dtype=np.float32)
        frames.reshape(-1)[: samples.size] = samples

        contexts = np.empty((block_frames, context_samples), dtype=np.float32)
        contexts[0] = previous_context
        if block_frames > 1:
            contexts[1:] = frames[:-1, -context_samples:]
        previous_context = frames[-1, -context_samples:].copy()
        yield np.concatenate((contexts, frames), axis=1)


class SequenceVadSession:
    """Single-threaded ONNX Runtime wrapper around ``silero_vad_16k_sequence.onnx``."""

    def __init__(
        self,
        model_path: str | Path,
        *,
        sampling_rate: int = SAMPLE_RATE,
        max_frames: int = DEFAULT_MAX_FRAMES,
    ) -> None:
        if sampling_rate != SAMPLE_RATE:
            raise ValueError(f"Unsupported sampling_rate {sampling_rate}; expected {SAMPLE_RATE}")
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.inter_op_num_threads = 1
        options.intra_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.session = ort.InferenceSession(
            str(model_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.sampling_rate = sampling_rate
        self.max_frames = max_frames

    def audio_forward(
        self,
        audio: np.ndarray,
        sampling_rate: int = SAMPLE_RATE,
        max_frames: int | None = None,
    ) -> np.ndarray:
        """Return 1-D float32 per-frame speech probabilities for 16 kHz mono audio."""
        if sampling_rate != self.sampling_rate:
            raise ValueError(
                f"Unsupported sampling_rate {sampling_rate}; expected {self.sampling_rate}"
            )
        samples = _to_float32_mono(audio)
        block_limit = self.max_frames if max_frames is None else max_frames
        hidden = np.zeros(_STATE_SHAPE, dtype=np.float32)
        cell = np.zeros(_STATE_SHAPE, dtype=np.float32)
        probabilities: list[np.ndarray] = []
        for block in frame_blocks(samples, max_frames=block_limit):
            values, hidden, cell = self.session.run(
                ["speech_probs", "hn", "cn"],
                {"input": block, "h": hidden, "c": cell},
            )
            probabilities.append(values)
        if not probabilities:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(probabilities).reshape(-1)


def speech_timestamps_from_probs(
    speech_probs: Sequence[float] | np.ndarray,
    *,
    threshold: float = DEFAULT_VAD_THRESHOLD,
    sampling_rate: int = SAMPLE_RATE,
    min_speech_duration_ms: int = DEFAULT_MIN_SPEECH_DURATION_MS,
    max_speech_duration_s: float = float("inf"),
    min_silence_duration_ms: int = DEFAULT_MIN_SILENCE_DURATION_MS,
    speech_pad_ms: int = DEFAULT_SPEECH_PAD_MS,
    audio_length_samples: int | None = None,
    neg_threshold: float | None = None,
    min_silence_at_max_speech: int = 98,
    use_max_poss_sil_at_max_speech: bool = True,
) -> list[dict[str, int]]:
    """Convert Silero per-frame speech probabilities into padded sample-coordinate segments."""
    if sampling_rate != SAMPLE_RATE:
        raise ValueError(f"Unsupported sampling_rate {sampling_rate}; expected {SAMPLE_RATE}")
    window_size_samples = FRAME_SAMPLES
    if audio_length_samples is None:
        audio_length_samples = len(speech_probs) * window_size_samples

    min_speech_samples = sampling_rate * min_speech_duration_ms / 1000
    speech_pad_samples = sampling_rate * speech_pad_ms / 1000
    max_speech_samples = (
        sampling_rate * max_speech_duration_s - window_size_samples - 2 * speech_pad_samples
    )
    min_silence_samples = sampling_rate * min_silence_duration_ms / 1000
    min_silence_samples_at_max_speech = sampling_rate * min_silence_at_max_speech / 1000

    triggered = False
    speeches: list[dict[str, int]] = []
    current_speech: dict[str, int] = {}

    if neg_threshold is None:
        neg_threshold = max(threshold - 0.15, 0.01)
    temp_end = 0
    prev_end = next_start = 0
    possible_ends: list[tuple[int, int]] = []

    for i, speech_prob in enumerate(speech_probs):
        cur_sample = window_size_samples * i

        if (speech_prob >= threshold) and temp_end:
            sil_dur = cur_sample - temp_end
            if sil_dur > min_silence_samples_at_max_speech:
                possible_ends.append((temp_end, sil_dur))
            temp_end = 0
            if next_start < prev_end:
                next_start = cur_sample

        if (speech_prob >= threshold) and not triggered:
            triggered = True
            current_speech["start"] = cur_sample
            continue

        if triggered and (cur_sample - current_speech["start"] > max_speech_samples):
            if use_max_poss_sil_at_max_speech and possible_ends:
                prev_end, dur = max(possible_ends, key=lambda item: item[1])
                current_speech["end"] = prev_end
                speeches.append(current_speech)
                current_speech = {}
                next_start = prev_end + dur

                if next_start < prev_end + cur_sample:
                    current_speech["start"] = next_start
                else:
                    triggered = False
                prev_end = next_start = temp_end = 0
                possible_ends = []
            elif prev_end:
                current_speech["end"] = prev_end
                speeches.append(current_speech)
                current_speech = {}
                if next_start < prev_end:
                    triggered = False
                else:
                    current_speech["start"] = next_start
                prev_end = next_start = temp_end = 0
                possible_ends = []
            else:
                current_speech["end"] = cur_sample
                speeches.append(current_speech)
                current_speech = {}
                if temp_end or speech_prob < neg_threshold:
                    triggered = False
                else:
                    current_speech["start"] = cur_sample
                prev_end = next_start = temp_end = 0
                possible_ends = []
                continue

        if (speech_prob < neg_threshold) and triggered:
            if not temp_end:
                temp_end = cur_sample
            sil_dur_now = cur_sample - temp_end

            if (
                not use_max_poss_sil_at_max_speech
                and sil_dur_now > min_silence_samples_at_max_speech
            ):
                prev_end = temp_end

            if sil_dur_now < min_silence_samples:
                continue
            current_speech["end"] = temp_end
            if (current_speech["end"] - current_speech["start"]) > min_speech_samples:
                speeches.append(current_speech)
            current_speech = {}
            prev_end = next_start = temp_end = 0
            triggered = False
            possible_ends = []
            continue

    if current_speech and (audio_length_samples - current_speech["start"]) > min_speech_samples:
        current_speech["end"] = audio_length_samples
        speeches.append(current_speech)

    for i, speech in enumerate(speeches):
        if i == 0:
            speech["start"] = int(max(0, speech["start"] - speech_pad_samples))
        if i != len(speeches) - 1:
            silence_duration = speeches[i + 1]["start"] - speech["end"]
            if silence_duration < 2 * speech_pad_samples:
                speech["end"] += int(silence_duration // 2)
                speeches[i + 1]["start"] = int(
                    max(0, speeches[i + 1]["start"] - silence_duration // 2)
                )
            else:
                speech["end"] = int(min(audio_length_samples, speech["end"] + speech_pad_samples))
                speeches[i + 1]["start"] = int(
                    max(0, speeches[i + 1]["start"] - speech_pad_samples)
                )
        else:
            speech["end"] = int(min(audio_length_samples, speech["end"] + speech_pad_samples))

    return speeches


class ParallelSequenceVad:
    """Multi-core Silero sequence VAD that chunks long audio with LSTM warmup overlap."""

    def __init__(
        self,
        load_model: Callable[[], Any],
        timestamps_from_probs: Callable[..., list[dict[str, int]]],
        *,
        workers: int,
        chunk_seconds: float = PARALLEL_CHUNK_SECONDS,
        warmup_seconds: float = WARMUP_SECONDS,
    ) -> None:
        self.load_model = load_model
        self.timestamps_from_probs = timestamps_from_probs
        self.workers = max(1, workers)
        self.chunk_frames = max(1, int(chunk_seconds * SAMPLE_RATE / FRAME_SAMPLES))
        self.warmup_frames = int(warmup_seconds * SAMPLE_RATE / FRAME_SAMPLES)
        self.models: list[Any] = []

    def __call__(self, audio: Any, model: Any, **options: Any) -> list[dict[str, int]]:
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

        while len(self.models) < chunks:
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


class SileroOnnxVad:
    """Silero sequence VAD returning speech segments in seconds."""

    def __init__(
        self,
        model_path: str | Path,
        *,
        workers: int | None = None,
        session_factory: Callable[[Path], Any] = SequenceVadSession,
    ) -> None:
        self.model_path = Path(model_path)
        self.session_factory = session_factory
        worker_count = min(MAX_VAD_WORKERS, os.cpu_count() or 1) if workers is None else workers
        self.model = session_factory(self.model_path)
        self.parallel_vad = ParallelSequenceVad(
            lambda: self.session_factory(self.model_path),
            speech_timestamps_from_probs,
            workers=max(1, worker_count),
        )

    def detect(self, samples: np.ndarray) -> list[VadSegment]:
        speech_timestamps = self.parallel_vad(
            samples,
            self.model,
            threshold=DEFAULT_VAD_THRESHOLD,
            min_speech_duration_ms=DEFAULT_MIN_SPEECH_DURATION_MS,
            min_silence_duration_ms=DEFAULT_MIN_SILENCE_DURATION_MS,
            speech_pad_ms=DEFAULT_SPEECH_PAD_MS,
        )
        return [
            (float(ts["start"]) / SAMPLE_RATE, float(ts["end"]) / SAMPLE_RATE)
            for ts in speech_timestamps
        ]


__all__ = [
    "CONTEXT_SAMPLES",
    "DEFAULT_MAX_FRAMES",
    "DEFAULT_MIN_SILENCE_DURATION_MS",
    "DEFAULT_MIN_SPEECH_DURATION_MS",
    "DEFAULT_SPEECH_PAD_MS",
    "DEFAULT_VAD_THRESHOLD",
    "FRAME_SAMPLES",
    "MAX_VAD_WORKERS",
    "PARALLEL_CHUNK_SECONDS",
    "ParallelSequenceVad",
    "SAMPLE_RATE",
    "SequenceVadSession",
    "SileroOnnxVad",
    "WARMUP_SECONDS",
    "frame_blocks",
    "speech_timestamps_from_probs",
]
