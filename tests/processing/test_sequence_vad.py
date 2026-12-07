from pathlib import Path

import numpy as np
import pytest

from stt_vault.processing.diarization.models import SILERO_VAD_MODEL, resolve_model_path
from stt_vault.processing.diarization.vad import (
    ParallelSequenceVad,
    SequenceVadSession,
    SileroOnnxVad,
    frame_blocks,
    speech_timestamps_from_probs,
)


class FrameIndexModel:
    """Fake sequence model reporting each 512-sample frame's value to verify chunk stitching."""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def audio_forward(self, samples: np.ndarray, sampling_rate: int = 16000) -> np.ndarray:
        assert sampling_rate == 16000
        self.calls.append(samples.size)
        return samples[::512].astype(np.float32)


def _frame_indexed_audio(frames: int) -> np.ndarray:
    return np.repeat(np.arange(frames, dtype=np.float32), 512)


def _probs_passthrough(probs, **_options):
    return probs


def test_frame_blocks_prefixes_64_context_samples_and_zero_pads_tail() -> None:
    audio = np.arange(512 + 100, dtype=np.float32)
    blocks = list(frame_blocks(audio, max_frames=512))

    assert len(blocks) == 1
    assert blocks[0].shape == (2, 64 + 512)
    np.testing.assert_array_equal(blocks[0][0, :64], np.zeros(64, dtype=np.float32))
    np.testing.assert_array_equal(blocks[0][0, 64:], np.arange(512, dtype=np.float32))
    np.testing.assert_array_equal(blocks[0][1, :64], np.arange(512 - 64, 512, dtype=np.float32))
    np.testing.assert_array_equal(
        blocks[0][1, 64 : 64 + 100], np.arange(512, 612, dtype=np.float32)
    )
    np.testing.assert_array_equal(blocks[0][1, 64 + 100 :], np.zeros(412, dtype=np.float32))


def test_speech_timestamps_from_probs_finds_padded_segments() -> None:
    probs = [0.0] * 10 + [0.9] * 20 + [0.0] * 20
    segments = speech_timestamps_from_probs(
        probs,
        threshold=0.55,
        min_speech_duration_ms=250,
        min_silence_duration_ms=100,
        speech_pad_ms=30,
        audio_length_samples=len(probs) * 512,
    )

    assert len(segments) == 1
    assert segments[0]["start"] == 10 * 512 - 480
    assert segments[0]["end"] > 30 * 512


def test_parallel_vad_stitches_chunks_back_in_frame_order() -> None:
    models = [FrameIndexModel() for _ in range(3)]
    vad = ParallelSequenceVad(
        lambda: models.pop(), _probs_passthrough, workers=3, chunk_seconds=3.2, warmup_seconds=1.6
    )
    first = FrameIndexModel()

    probabilities = vad(_frame_indexed_audio(400), first)

    assert probabilities == list(range(400))
    assert first.calls == [133 * 512]
    assert sorted(len(m.calls) for m in vad.models[1:]) == [1, 1]


def test_short_recordings_take_the_exact_single_stream_path() -> None:
    model = FrameIndexModel()
    vad = ParallelSequenceVad(lambda: FrameIndexModel(), _probs_passthrough, workers=8)

    assert vad(_frame_indexed_audio(1000), model) == list(range(1000))
    assert model.calls == [1000 * 512]


def test_silero_onnx_vad_returns_seconds_using_injected_session(tmp_path: Path) -> None:
    class StubSession:
        def audio_forward(self, samples: np.ndarray, sampling_rate: int = 16000) -> np.ndarray:
            n_frames = (samples.size + 511) // 512
            probs = np.zeros(n_frames, dtype=np.float32)
            probs[5:35] = 0.95
            return probs

    vad = SileroOnnxVad(
        tmp_path / "silero.onnx",
        workers=2,
        session_factory=lambda _path: StubSession(),
    )
    segments = vad.detect(np.zeros(16000 * 3, dtype=np.float32))

    assert len(segments) == 1
    start, end = segments[0]
    assert 0.05 < start < 0.12
    assert 1.1 < end < 1.3


def test_silero_onnx_vad_defaults_detect_soft_speech_and_bridge_short_pauses(
    tmp_path: Path,
) -> None:
    class StubSession:
        def audio_forward(self, samples: np.ndarray, sampling_rate: int = 16000) -> np.ndarray:
            n_frames = (samples.size + 511) // 512
            probs = np.zeros(n_frames, dtype=np.float32)
            probs[10:20] = 0.48
            # 8 frames = 256 ms pause (< 400 ms default): should be bridged.
            probs[28:38] = 0.48
            # 16 frames = 512 ms pause (> 400 ms default): should split.
            probs[54:66] = 0.48
            return probs

    vad = SileroOnnxVad(
        tmp_path / "silero.onnx",
        workers=1,
        session_factory=lambda _path: StubSession(),
    )
    segments = vad.detect(np.zeros(90 * 512, dtype=np.float32))

    assert len(segments) == 2
    assert segments[0] == pytest.approx((0.24, 1.296), abs=1e-4)
    assert segments[1] == pytest.approx((1.648, 2.192), abs=1e-4)


def test_sequence_vad_onnx_parallel_matches_single_stream_when_cached() -> None:
    pytest.importorskip("onnxruntime")
    try:
        model_path = resolve_model_path(
            SILERO_VAD_MODEL,
            downloader=lambda _url, _dst: (_ for _ in ()).throw(RuntimeError("offline")),
        )
    except Exception:
        pytest.skip("Silero sequence ONNX model is not cached locally")

    rng = np.random.default_rng(1)
    seconds = np.arange(16000 * 90) / 16000
    voiced = (np.sin(2 * np.pi * 0.3 * seconds) > 0).astype(np.float32)
    audio = (0.3 * voiced * np.sin(2 * np.pi * 180 * seconds)).astype(np.float32)
    audio += 0.01 * rng.normal(size=audio.size).astype(np.float32)

    single = SequenceVadSession(model_path)
    exact = single.audio_forward(audio)
    vad = ParallelSequenceVad(
        lambda: SequenceVadSession(model_path),
        speech_timestamps_from_probs,
        workers=3,
        chunk_seconds=30,
        warmup_seconds=5,
    )
    parallel = vad.probabilities(audio, single)

    assert parallel.shape == exact.shape
    assert np.mean(np.abs(parallel - exact) < 1e-3) > 0.9
