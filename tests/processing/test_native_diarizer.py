import json
import os
import subprocess
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from stt_vault.processing.diarization import (
    AudioFormatError as PackageAudioFormatError,
)
from stt_vault.processing.diarization import (
    _create_onnx_diarizer,
    _linear_sum_assignment_max,
    native,
)
from stt_vault.processing.diarization.contracts import AudioFormatError
from stt_vault.processing.diarization.native import NativeOnnxDiarizer, resolve_native_diarizer_bin


def _dummy_models(tmp_path: Path) -> Path:
    from stt_vault.processing.diarization.models import CAMPPLUS_MODEL, SILERO_VAD_MODEL

    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    for spec in (SILERO_VAD_MODEL, CAMPPLUS_MODEL):
        (models_dir / spec.filename).write_bytes(b"stub")
    return models_dir


def test_resolve_native_diarizer_bin_prefers_executable_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    exe = tmp_path / "stt-diarize"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)

    monkeypatch.setenv("DIARIZATION_BIN", str(exe))
    assert resolve_native_diarizer_bin() == exe

    monkeypatch.setenv("DIARIZATION_BIN", str(tmp_path / "missing"))
    assert resolve_native_diarizer_bin() is None


def test_native_diarizer_maps_empty_success_and_error_exit_codes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert PackageAudioFormatError is AudioFormatError
    models_dir = _dummy_models(tmp_path)
    monkeypatch.setattr(native, "_verify_existing", None, raising=False)
    monkeypatch.setattr(
        native, "resolve_model_path", lambda spec, models_dir=None: tmp_path / spec.filename
    )

    binary = tmp_path / "stt-diarize"
    binary.write_text("", encoding="utf-8")
    diarizer = NativeOnnxDiarizer(device="cpu", models_dir=models_dir, binary_path=binary)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=2, stdout="", stderr="Bad WAV rate"),
    )
    with pytest.raises(AudioFormatError, match="Bad WAV rate"):
        diarizer.diarize("bad.wav")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=1, stdout="", stderr="ORT failure token=secret-value /private/model.onnx"
        ),
    )
    with pytest.raises(RuntimeError, match="exit code 1") as exc_info:
        diarizer.diarize("fail.wav")
    assert "secret-value" not in str(exc_info.value)
    assert "/private/model.onnx" not in str(exc_info.value)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout='{"empty": true}\n', stderr=""
        ),
    )
    assert diarizer.diarize("silence.wav") is None

    payload = {
        "empty": False,
        "raw_segments": [{"speaker": "SPEAKER_01", "start": 0.0, "end": 1.2}],
        "raw_speakers_detected": 1,
        "merged_speakers_detected": 1,
        "merged_segments": [{"speaker": "SPEAKER_01", "start": 0.0, "end": 1.2}],
        "vad": [[0.0, 1.2]],
        "speaker_centroids": {"SPEAKER_01": [0.25, 0.75]},
        "timing_stats": {"vad_time": 0.1, "total_time": 0.2},
    }
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(payload), stderr=""
        ),
    )
    res = diarizer.diarize("ok.wav")
    assert res is not None
    assert res["vad"] == [(0.0, 1.2)]
    assert res["speaker_centroids"] == {"SPEAKER_01": [0.25, 0.75]}


def test_create_onnx_diarizer_routes_to_native_unless_disabled_or_cuda(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    exe = tmp_path / "stt-diarize"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.setenv("DIARIZATION_BIN", str(exe))
    monkeypatch.setattr(
        native, "resolve_model_path", lambda spec, models_dir=None: tmp_path / spec.filename
    )

    monkeypatch.delenv("DIARIZATION_BACKEND", raising=False)
    created = _create_onnx_diarizer("auto", clustering_max_memory_mb=256, models_dir=tmp_path)
    assert isinstance(created, NativeOnnxDiarizer)

    calls: list[str] = []

    class FakePythonOnnx:
        def __init__(self, *, device: str, **_kwargs) -> None:
            calls.append(device)

        def diarize(self, _wav_path: str, *, generate_colors: bool = False):
            return None

    import stt_vault.processing.diarization.pipeline as pipeline_mod

    monkeypatch.setattr(pipeline_mod, "OnnxDiarizer", FakePythonOnnx)
    monkeypatch.setenv("DIARIZATION_BACKEND", "python")
    _create_onnx_diarizer("cpu", models_dir=tmp_path)
    monkeypatch.delenv("DIARIZATION_BACKEND")
    _create_onnx_diarizer("cuda", models_dir=tmp_path)
    assert calls == ["cpu", "cuda"]


def test_linear_sum_assignment_max_edge_cases() -> None:
    assert _linear_sum_assignment_max([]) == ([], [])
    # More rows than columns (3x2)
    rows, cols = _linear_sum_assignment_max([[0.9, 0.1], [0.8, 0.7], [0.2, 0.95]])
    assert len(rows) == 2
    assert sum(
        [[0.9, 0.1], [0.8, 0.7], [0.2, 0.95]][r][c] for r, c in zip(rows, cols, strict=True)
    ) == pytest.approx(1.85)

    # Fewer rows than columns (2x3) with ties & negatives
    mat = [[-1.0, 0.5, 0.5], [0.4, 0.4, -2.0]]
    rows2, cols2 = _linear_sum_assignment_max(mat)
    assert rows2 == [0, 1]
    assert sum(mat[r][c] for r, c in zip(rows2, cols2, strict=True)) == pytest.approx(0.9)


def test_lean_core_imports_without_heavy_optional_packages() -> None:
    script = """
import sys
from importlib.abc import MetaPathFinder

BLOCKED = {"numpy", "scipy", "onnxruntime", "openai"}

class Guard(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in BLOCKED:
            raise ImportError(f"blocked import: {fullname}")
        return None

sys.meta_path.insert(0, Guard())
import stt_vault.core.app
import stt_vault.processing.diarization
import stt_vault.processing.openai_client
import stt_vault.processing.summary_service
import stt_vault.processing.transcription
import stt_vault.processing.visual
assert stt_vault.processing.visual.frame_difference(b"\\x00\\xff", b"\\x0a\\xfa") == 7.5
"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    subprocess.run([sys.executable, "-c", script], check=True, env=env)


def test_compiled_native_diarizer_matches_python_onnx_when_available(tmp_path: Path) -> None:
    binary = resolve_native_diarizer_bin() or (
        Path(__file__).resolve().parents[2] / "native" / "stt-diarize"
    )
    models_dir = os.environ.get("DIARIZATION_MODELS_DIR")
    if not binary.is_file() or not models_dir:
        pytest.skip("Native stt-diarize binary or DIARIZATION_MODELS_DIR not set")

    from stt_vault.processing.diarization.pipeline import OnnxDiarizer

    sr = 16000
    t = np.arange(sr * 3, dtype=np.float32) / sr
    tone = (
        0.25
        * (np.sin(2 * np.pi * 150 * t) + 0.5 * np.sin(2 * np.pi * 300 * t))
        * (0.5 + 0.5 * np.sin(2 * np.pi * 3.5 * t))
    )
    silence = np.zeros(sr, dtype=np.float32)
    audio = np.concatenate([silence, tone, silence]).astype(np.float32)
    wav_path = tmp_path / "parity.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes((np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())

    py_res = OnnxDiarizer(device="cpu", models_dir=Path(models_dir)).diarize(str(wav_path))
    nat_res = NativeOnnxDiarizer(
        device="cpu", models_dir=Path(models_dir), binary_path=binary
    ).diarize(str(wav_path))

    assert py_res is not None and nat_res is not None
    assert py_res["vad"] == nat_res["vad"]
    assert set(py_res["speaker_centroids"]) == set(nat_res["speaker_centroids"])
    for spk, py_vec in py_res["speaker_centroids"].items():
        nat_vec = np.asarray(nat_res["speaker_centroids"][spk], dtype=np.float32)
        cos = float(np.dot(py_vec, nat_vec) / (np.linalg.norm(py_vec) * np.linalg.norm(nat_vec)))
        assert cos >= 0.9999
