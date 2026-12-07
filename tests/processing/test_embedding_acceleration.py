import numpy as np
import pytest

from stt_vault.processing.diarization.embeddings import (
    CPU_BATCH_SIZE,
    CUDA_BATCH_SIZE,
    EMBEDDING_DIM,
    MIN_TRACED_FRAMES,
    CamPlusPlusEmbedder,
    resolve_onnx_providers,
)


def test_resolve_onnx_providers_maps_devices_cleanly() -> None:
    assert resolve_onnx_providers("cpu", ["CUDAExecutionProvider", "CPUExecutionProvider"]) == (
        ["CPUExecutionProvider"],
        "cpu",
    )
    assert resolve_onnx_providers("auto", ["CUDAExecutionProvider", "CPUExecutionProvider"]) == (
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
        "cuda",
    )
    assert resolve_onnx_providers("auto", ["CPUExecutionProvider"]) == (
        ["CPUExecutionProvider"],
        "cpu",
    )
    assert resolve_onnx_providers("mps", ["CoreMLExecutionProvider", "CPUExecutionProvider"]) == (
        ["CoreMLExecutionProvider", "CPUExecutionProvider"],
        "coreml",
    )
    with pytest.raises(RuntimeError, match="CUDAExecutionProvider"):
        resolve_onnx_providers("cuda", ["CPUExecutionProvider"])
    with pytest.raises(ValueError, match="Unsupported"):
        resolve_onnx_providers("tpu", ["CPUExecutionProvider"])


def test_auto_device_falls_back_to_cpu_if_cuda_session_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    ort = pytest.importorskip("onnxruntime")
    created: list[list[str]] = []

    class FakeSession:
        def get_inputs(self):
            return [type("Input", (), {"name": "x"})()]

        def get_outputs(self):
            return [type("Output", (), {"name": "embedding"})()]

    def fake_inference_session(_path, *, sess_options, providers):
        del sess_options
        created.append(list(providers))
        if "CUDAExecutionProvider" in providers:
            raise RuntimeError("libcudnn missing")
        return FakeSession()

    monkeypatch.setattr(
        ort, "get_available_providers", lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
    )
    monkeypatch.setattr(ort, "InferenceSession", fake_inference_session)

    embedder = CamPlusPlusEmbedder(tmp_path / "model.onnx", device="auto")

    assert created == [
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
        ["CPUExecutionProvider"],
    ]
    assert embedder.effective_device == "cpu"
    assert embedder.batch_size == CPU_BATCH_SIZE


def test_camplusplus_embedder_clamps_relu_pads_short_frames_and_restores_order() -> None:
    recorded_shapes: list[tuple[int, int, int]] = []

    class FakeSession:
        def get_inputs(self):
            return [type("Input", (), {"name": "x"})()]

        def get_outputs(self):
            return [type("Output", (), {"name": "embedding"})()]

        def run(self, _outputs, inputs):
            batch = inputs["x"]
            recorded_shapes.append(batch.shape)
            # Encode each row's first-frame bin-0 value across dim 0, plus a negative dim 1.
            out = np.zeros((batch.shape[0], EMBEDDING_DIM), dtype=np.float32)
            out[:, 0] = batch[:, 0, 0]
            out[:, 1] = -2.5
            return [out]

    embedder = CamPlusPlusEmbedder(session=FakeSession(), device="cpu", batch_size=2)
    fbanks = [
        np.full((150, 80), 3.0, dtype=np.float32),
        np.full((1, 80), 1.0, dtype=np.float32),
        np.empty((0, 80), dtype=np.float32),
        np.full((50, 80), 2.0, dtype=np.float32),
    ]

    embeddings = embedder.extract(fbanks)

    assert embeddings.shape == (4, EMBEDDING_DIM)
    assert recorded_shapes == [(2, MIN_TRACED_FRAMES, 80), (1, 50, 80), (1, 150, 80)]
    np.testing.assert_allclose(embeddings[:, 0], [3.0, 1.0, 0.0, 2.0])
    # Negative values from pre-ReLU BatchNorm1d are clamped to 0.0 for Senko compatibility.
    np.testing.assert_array_equal(embeddings[:, 1], np.zeros(4, dtype=np.float32))


def test_camplusplus_embedding_does_not_depend_on_batch_neighbours() -> None:
    class MeanPoolingSession:
        """Pools over time like CAM++ statistics pooling, so padding frames would leak in."""

        def get_inputs(self):
            return [type("Input", (), {"name": "x"})()]

        def get_outputs(self):
            return [type("Output", (), {"name": "embedding"})()]

        def run(self, _outputs, inputs):
            batch = inputs["x"]
            out = np.zeros((batch.shape[0], EMBEDDING_DIM), dtype=np.float32)
            out[:, 0] = batch.mean(axis=1)[:, 0]
            return [out]

    short = np.full((40, 80), 2.0, dtype=np.float32)
    long = np.full((148, 80), 1.0, dtype=np.float32)

    alone = CamPlusPlusEmbedder(session=MeanPoolingSession(), device="cpu", batch_size=4)
    batched = CamPlusPlusEmbedder(session=MeanPoolingSession(), device="cpu", batch_size=64)

    assert alone.extract([short])[0, 0] == 2.0
    assert batched.extract([short, long, long, long])[0, 0] == 2.0


def test_camplusplus_embedder_rejects_non_finite_and_handles_empty() -> None:
    class NaNSession:
        def run(self, _outputs, inputs):
            return [np.full((inputs["x"].shape[0], EMBEDDING_DIM), float("nan"), dtype=np.float32)]

    embedder = CamPlusPlusEmbedder(session=NaNSession(), device="cuda")
    assert embedder.batch_size == CUDA_BATCH_SIZE
    assert embedder.extract([]).shape == (0, EMBEDDING_DIM)

    with pytest.raises(RuntimeError, match="Non-finite"):
        embedder.extract([np.ones((10, 80), dtype=np.float32)])
