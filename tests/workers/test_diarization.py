import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from pydantic import ValidationError

from stt_vault.core.models.api import DiarizationResult
from stt_vault.processing.diarization import (
    DiarizerManager,
    _create_onnx_diarizer,
    onnx_diarizer_factory,
)
from stt_vault.processing.diarization.contracts import ProviderDiarizationPayload
from stt_vault.processing.diarization.pipeline import (
    AudioFormatError,
    OnnxDiarizer,
    load_wav_16k_mono,
)
from stt_vault.workers.worker import create_diarizer


def _write_wav(
    path: Path, samples: np.ndarray, *, sample_rate: int = 16000, channels: int = 1
) -> None:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(channels)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm.tobytes())


def test_diarization_model_rejects_malformed_provider_data() -> None:
    with pytest.raises(ValidationError):
        DiarizationResult.model_validate(
            {
                "raw_segments": [{"start": "bad", "end": 1.0, "speaker": "SPEAKER_00"}],
                "merged_segments": [],
                "speaker_centroids": {},
                "timing_stats": {},
            }
        )


def test_diarizer_manager_rejects_malformed_provider_result() -> None:
    class MalformedProvider:
        def diarize(
            self, _wav_path: str, *, generate_colors: bool = False
        ) -> ProviderDiarizationPayload:
            assert not generate_colors
            return {
                "raw_segments": [{"start": "bad", "end": 1.0, "speaker": "SPEAKER_00"}],
                "merged_segments": [],
                "speaker_centroids": {},
                "timing_stats": {},
            }

    manager = DiarizerManager(device="cpu", idle_timeout_seconds=1)
    manager._diarizer = MalformedProvider()

    with pytest.raises(ValidationError):
        manager.diarize("audio.wav")


@pytest.mark.parametrize(
    "bad_centroid",
    [
        "not-a-centroid",
        [[0.1, 0.2]],
        [True, False],
        [float("nan"), 0.1],
        np.array([["a", "b"]]),
        np.array([np.nan, 0.1], dtype=np.float32),
        np.array([[0.1, 0.2]], dtype=np.float32),
    ],
)
def test_diarizer_manager_rejects_malformed_provider_centroid(bad_centroid: object) -> None:
    class MalformedProvider:
        def diarize(
            self, _wav_path: str, *, generate_colors: bool = False
        ) -> ProviderDiarizationPayload:
            assert not generate_colors
            return {
                "raw_segments": [],
                "merged_segments": [],
                "speaker_centroids": {"SPEAKER_00": bad_centroid},  # type: ignore[dict-item]
                "timing_stats": {},
            }

    manager = DiarizerManager(device="cpu", idle_timeout_seconds=1)
    manager._diarizer = MalformedProvider()

    with pytest.raises(ValueError, match="invalid speaker centroid"):
        manager.diarize("audio.wav")


def test_diarizer_manager_accepts_list_and_array_centroids() -> None:
    class MixedCentroidProvider:
        def diarize(
            self, _wav_path: str, *, generate_colors: bool = False
        ) -> ProviderDiarizationPayload:
            assert not generate_colors
            return {
                "raw_segments": [],
                "merged_segments": [],
                "speaker_centroids": {
                    "SPEAKER_01": [0.25, 0.75],
                    "SPEAKER_02": np.array([0.5, 0.5], dtype=np.float32),
                },
                "timing_stats": {},
            }

    manager = DiarizerManager(device="cpu", idle_timeout_seconds=1)
    manager._diarizer = MixedCentroidProvider()
    result = manager.diarize("audio.wav")
    assert result is not None
    assert result.speaker_centroids == {
        "SPEAKER_01": [0.25, 0.75],
        "SPEAKER_02": [0.5, 0.5],
    }


def test_diarizer_manager_uses_injected_factory() -> None:
    calls: list[str] = []

    class EmptyProvider:
        def diarize(
            self, _wav_path: str, *, generate_colors: bool = False
        ) -> ProviderDiarizationPayload | None:
            assert not generate_colors
            return None

    provider = EmptyProvider()
    manager = DiarizerManager(
        device="cpu",
        idle_timeout_seconds=1,
        diarizer_factory=lambda device: calls.append(device) or provider,
    )

    assert manager.diarize("audio.wav") is None
    assert calls == ["cpu"]
    assert manager._diarizer is provider


def test_onnx_factory_and_create_diarizer_forward_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: list[tuple[str, float, Path | None]] = []

    class FakeOnnxDiarizer:
        def __init__(
            self,
            *,
            device: str,
            clustering_max_memory_mb: float,
            models_dir: Path | None,
        ) -> None:
            captured.append((device, clustering_max_memory_mb, models_dir))

        def diarize(
            self, _wav_path: str, *, generate_colors: bool = False
        ) -> ProviderDiarizationPayload:
            return {
                "raw_segments": [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_01"}],
                "merged_segments": [{"start": 0.0, "end": 1.0, "speaker": "SPEAKER_01"}],
                "speaker_centroids": {"SPEAKER_01": np.array([0.25, 0.75], dtype=np.float32)},
                "timing_stats": {"total_time": 0.5},
                "vad": [(0.0, 1.0)],
            }

    monkeypatch.setattr("stt_vault.processing.diarization.OnnxDiarizer", FakeOnnxDiarizer)

    _create_onnx_diarizer("cpu", clustering_max_memory_mb=256, models_dir=tmp_path)
    factory = onnx_diarizer_factory(128, models_dir=tmp_path)
    factory("cuda")

    settings = SimpleNamespace(
        senko_device="auto",
        diarizer_idle_timeout_seconds=60,
        clustering_max_memory_mb=512.0,
        diarization_models_dir=tmp_path,
    )
    manager = create_diarizer(settings)
    result = manager.diarize("audio.wav")

    assert captured == [
        ("cpu", 256, tmp_path),
        ("cuda", 128, tmp_path),
        ("auto", 512.0, tmp_path),
    ]
    assert result is not None
    assert result.speaker_centroids == {"SPEAKER_01": [0.25, 0.75]}
    assert "senko_resource_stats" in result.timing_stats
    assert isinstance(result.timing_stats["manager_diarize_wall_time"], float)


def test_load_wav_validates_16k_mono_pcm(tmp_path: Path) -> None:
    bad_rate = tmp_path / "48k.wav"
    _write_wav(bad_rate, np.zeros(1600, dtype=np.float32), sample_rate=48000)
    with pytest.raises(AudioFormatError, match="16kHz mono 16-bit"):
        load_wav_16k_mono(bad_rate)

    stereo = tmp_path / "stereo.wav"
    _write_wav(stereo, np.zeros(1600, dtype=np.float32), channels=2)
    with pytest.raises(AudioFormatError, match="16kHz mono 16-bit"):
        load_wav_16k_mono(stereo)


def test_onnx_diarizer_pipeline_orders_speakers_and_merges_segments(tmp_path: Path) -> None:
    wav_path = tmp_path / "meeting.wav"
    _write_wav(wav_path, np.zeros(16000 * 12, dtype=np.float32))

    # Two VAD segments: first yields 1 short subsegment (speaker 0, 1.0s),
    # second yields 4 overlapping subsegments (speaker 1, ~3.3s total -> becomes SPEAKER_01).
    stub_vad = SimpleNamespace(detect=lambda _samples: [(0.0, 1.0), (2.0, 5.3)])

    def fake_extract(fbanks):
        embs = []
        for idx in range(len(fbanks)):
            if idx == 0:
                embs.append(np.array([1.0, 0.0], dtype=np.float32))
            else:
                embs.append(np.array([0.0, 1.0], dtype=np.float32))
        return np.stack(embs)

    stub_embedder = SimpleNamespace(extract=fake_extract)

    def fake_cluster(embeddings: np.ndarray) -> np.ndarray:
        return np.argmax(embeddings, axis=1)

    diarizer = OnnxDiarizer(
        device="cpu",
        vad=stub_vad,
        embedder=stub_embedder,
        clustering=fake_cluster,
    )
    payload = diarizer.diarize(str(wav_path))

    assert payload is not None
    assert payload["vad"] == [(0.0, 1.0), (2.0, 5.3)]
    assert payload["merged_segments"][0]["speaker"] == "SPEAKER_02"
    assert payload["merged_segments"][1]["speaker"] == "SPEAKER_01"
    np.testing.assert_allclose(payload["speaker_centroids"]["SPEAKER_01"], [0.0, 1.0])
    np.testing.assert_allclose(payload["speaker_centroids"]["SPEAKER_02"], [1.0, 0.0])
    assert set(payload["timing_stats"]) >= {
        "vad_time",
        "fbank_time",
        "embeddings_time",
        "clustering_time",
        "total_time",
    }


def test_onnx_diarizer_returns_none_when_no_speech_detected(tmp_path: Path) -> None:
    wav_path = tmp_path / "silence.wav"
    _write_wav(wav_path, np.zeros(16000, dtype=np.float32))
    diarizer = OnnxDiarizer(
        device="cpu",
        vad=SimpleNamespace(detect=lambda _samples: []),
        embedder=SimpleNamespace(extract=lambda _fb: AssertionError("should not run")),
        clustering=lambda _embs: np.empty(0, dtype=int),
    )

    assert diarizer.diarize(str(wav_path)) is None
