import logging
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from stt_vault.processing.diarization.vad import ParallelSequenceVad, install_sequence_vad


def _silero_diarizer() -> SimpleNamespace:
    def streaming_timestamps(*_args, **_kwargs):
        return []

    return SimpleNamespace(
        vad_model_type="silero",
        vad_model_silero=object(),
        get_speech_timestamps_silero=streaming_timestamps,
    )


def test_pyannote_vad_is_left_alone() -> None:
    model = object()
    diarizer = SimpleNamespace(vad_model_type="pyannote", vad_model_silero=model)

    assert not install_sequence_vad(diarizer)
    assert diarizer.vad_model_silero is model


def test_silero_vad_switches_to_sequence_model() -> None:
    sequence_vad = pytest.importorskip("silero_vad.sequence_vad")
    pytest.importorskip("onnxruntime")
    diarizer = _silero_diarizer()

    assert install_sequence_vad(diarizer, workers=4)
    assert isinstance(diarizer.vad_model_silero, sequence_vad.SileroVADSequence)
    assert isinstance(diarizer.get_speech_timestamps_silero, ParallelSequenceVad)
    assert diarizer.get_speech_timestamps_silero.workers == 4


def test_missing_sequence_support_keeps_streaming_vad(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(sys.modules, "silero_vad.utils_vad", None)
    diarizer = _silero_diarizer()
    original_model = diarizer.vad_model_silero

    with caplog.at_level(logging.WARNING):
        assert not install_sequence_vad(diarizer)

    assert diarizer.vad_model_silero is original_model
    assert [record.event_name for record in caplog.records] == ["diarization.sequence_vad_skipped"]


def test_unrecognized_senko_vad_interface_is_left_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        assert not install_sequence_vad(SimpleNamespace(vad_model_type="silero"))

    assert caplog.records[0].event_name == "diarization.sequence_vad_skipped"


def test_sequence_probabilities_match_streaming_model() -> None:
    torch = pytest.importorskip("torch")
    silero_vad = pytest.importorskip("silero_vad")
    pytest.importorskip("onnxruntime")

    rng = np.random.default_rng(0)
    seconds = np.arange(16000 * 6) / 16000
    voiced = (np.sin(2 * np.pi * 0.7 * seconds) > 0).astype(np.float32)
    harmonics = sum(np.sin(2 * np.pi * f * seconds) / i for i, f in enumerate((140, 280, 420), 1))
    audio = (0.3 * voiced * harmonics + 0.01 * rng.normal(size=seconds.size)).astype(np.float32)

    streaming = silero_vad.load_silero_vad()
    streaming.reset_states()
    expected = []
    for start in range(0, audio.size, 512):
        frame = torch.from_numpy(audio[start : start + 512])
        frame = torch.nn.functional.pad(frame, (0, 512 - frame.numel()))
        expected.append(streaming(frame, 16000).item())
    actual = silero_vad.load_silero_vad(sequence=True).audio_forward(audio)

    np.testing.assert_allclose(actual, expected, atol=1e-4)


class FrameIndexModel:
    """Fake sequence model: reports each 512-sample frame's value, so slicing errors show up."""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def audio_forward(self, samples: np.ndarray, sampling_rate: int = 16000) -> np.ndarray:
        self.calls.append(samples.size)
        return samples[::512].astype(np.float32)


def _frame_indexed_audio(frames: int) -> np.ndarray:
    return np.repeat(np.arange(frames, dtype=np.float32), 512)


def _probs_passthrough(probs, **_options):
    return probs


def test_parallel_vad_stitches_chunks_back_in_frame_order() -> None:
    models = [FrameIndexModel() for _ in range(3)]
    vad = ParallelSequenceVad(
        lambda: models.pop(), _probs_passthrough, workers=3, chunk_seconds=3.2, warmup_seconds=1.6
    )
    first = FrameIndexModel()

    probabilities = vad(_frame_indexed_audio(400), first)

    assert probabilities == list(range(400))
    # chunks of ~133 frames; later chunks also see 50 warm-up frames before their first frame
    assert first.calls == [133 * 512]
    assert sorted(len(m.calls) for m in vad.models[1:]) == [1, 1]


def test_short_recordings_take_the_exact_single_stream_path() -> None:
    model = FrameIndexModel()
    vad = ParallelSequenceVad(lambda: FrameIndexModel(), _probs_passthrough, workers=8)

    assert vad(_frame_indexed_audio(1000), model) == list(range(1000))
    assert model.calls == [1000 * 512]


def test_parallel_vad_matches_single_stream_away_from_chunk_starts() -> None:
    silero_vad = pytest.importorskip("silero_vad")
    pytest.importorskip("onnxruntime")
    from silero_vad.utils_vad import get_speech_timestamps_from_probs

    rng = np.random.default_rng(1)
    seconds = np.arange(16000 * 90) / 16000
    voiced = (np.sin(2 * np.pi * 0.3 * seconds) > 0).astype(np.float32)
    audio = (0.3 * voiced * np.sin(2 * np.pi * 180 * seconds)).astype(np.float32)
    audio += 0.01 * rng.normal(size=audio.size).astype(np.float32)
    exact = silero_vad.load_silero_vad(sequence=True).audio_forward(audio)

    vad = ParallelSequenceVad(
        lambda: silero_vad.load_silero_vad(sequence=True),
        get_speech_timestamps_from_probs,
        workers=3,
        chunk_seconds=30,
        warmup_seconds=5,
    )
    parallel = vad.probabilities(audio, silero_vad.load_silero_vad(sequence=True))

    assert parallel.shape == exact.shape
    assert np.mean(np.abs(parallel - exact) < 1e-3) > 0.9
