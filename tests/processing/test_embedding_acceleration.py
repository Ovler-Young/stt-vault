import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from stt_vault.processing.diarization.embeddings import (
    GuardedEmbeddingModel,
    cpu_supports_native_bf16,
    optimize_cpu_embedding_model,
)


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ("fpu sse avx2 avx512f amx_bf16 amx_tile", True),
        ("fpu sse avx2 avx512f avx512_bf16", True),
        ("fpu sse avx2 avx512f avx512_vnni", False),
    ],
)
def test_cpu_supports_native_bf16_reads_cpu_flags(
    tmp_path: Path, flags: str, expected: bool
) -> None:
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text(f"processor\t: 0\nmodel name\t: Test CPU\nflags\t\t: {flags}\n")

    assert cpu_supports_native_bf16(cpuinfo) is expected


def test_cpu_supports_native_bf16_without_cpuinfo(tmp_path: Path) -> None:
    assert not cpu_supports_native_bf16(tmp_path / "missing")


@pytest.mark.parametrize("device", ["cuda", "coreml", None])
def test_non_cpu_diarizers_keep_their_embedding_model(device: str | None) -> None:
    model = object()
    diarizer = SimpleNamespace(device=device, embeddings_model=model)

    assert not optimize_cpu_embedding_model(diarizer)
    assert diarizer.embeddings_model is model


def _pooling_model():
    torch = pytest.importorskip("torch")

    class TinyEmbedding(torch.nn.Module):
        """CAM++-shaped stand-in: (batch, frames, 80) -> (batch, 16) with conv, BN and pooling."""

        def __init__(self) -> None:
            super().__init__()
            self.conv = torch.nn.Conv1d(80, 32, kernel_size=3, padding=1)
            self.norm = torch.nn.BatchNorm1d(32)
            self.out = torch.nn.Linear(64, 16)

        def forward(self, features: torch.Tensor) -> torch.Tensor:
            hidden = torch.relu(self.norm(self.conv(features.permute(0, 2, 1))))
            return self.out(torch.cat([hidden.mean(-1), hidden.std(-1)], dim=-1))

    torch.manual_seed(0)
    return torch, TinyEmbedding().eval()


@pytest.mark.parametrize(("batch", "frames"), [(64, 150), (7, 150), (3, 97)])
def test_fp32_optimization_matches_eager_for_senko_batch_shapes(batch: int, frames: int) -> None:
    torch, model = _pooling_model()
    diarizer = SimpleNamespace(device="cpu", embeddings_model=model)

    assert optimize_cpu_embedding_model(diarizer, use_bf16=False)
    assert isinstance(diarizer.embeddings_model, GuardedEmbeddingModel)
    assert isinstance(diarizer.embeddings_model.optimized, torch.jit.ScriptModule)

    features = torch.randn(batch, frames, 80)
    with torch.no_grad():
        torch.testing.assert_close(
            diarizer.embeddings_model(features), model(features), atol=1e-5, rtol=1e-5
        )


def test_bf16_optimization_returns_close_fp32_embeddings() -> None:
    torch, model = _pooling_model()
    diarizer = SimpleNamespace(device="cpu", embeddings_model=model)

    assert optimize_cpu_embedding_model(diarizer, use_bf16=True)

    features = torch.randn(16, 150, 80)
    with torch.no_grad():
        optimized = diarizer.embeddings_model(features)
        expected = model(features)
    assert optimized.dtype == torch.float32
    similarity = torch.nn.functional.cosine_similarity(optimized, expected)
    assert similarity.min() > 0.99


def test_short_batches_use_the_eager_pooling_branch() -> None:
    torch = pytest.importorskip("torch")

    class SingleFramePooling(torch.nn.Module):
        """Mirror of CAM++'s statistics pooling, which special-cases a single frame."""

        def forward(self, features: torch.Tensor) -> torch.Tensor:
            x = features.permute(0, 2, 1)
            mean = x.mean(-1)
            std = x.std(-1) if x.size(-1) > 1 else torch.zeros_like(mean) + 1e-5
            return torch.cat([mean, std], dim=-1)

    model = SingleFramePooling().eval()
    diarizer = SimpleNamespace(device="cpu", embeddings_model=model)
    assert optimize_cpu_embedding_model(diarizer, use_bf16=False)

    with torch.no_grad():
        for frames in (1, 2, 150):
            features = torch.randn(4, frames, 80)
            embeddings = diarizer.embeddings_model(features)
            assert torch.isfinite(embeddings).all()
            torch.testing.assert_close(embeddings, model(features), atol=1e-5, rtol=1e-5)


def test_non_finite_optimized_output_falls_back_to_eager() -> None:
    torch = pytest.importorskip("torch")
    features = torch.randn(2, 150, 80)
    expected = torch.ones(2, 16)
    model = GuardedEmbeddingModel(
        optimized=lambda batch: torch.full((batch.shape[0], 16), float("nan")),
        eager=lambda batch: expected,
    )

    assert model(features) is expected


def test_scripted_models_are_left_alone() -> None:
    torch, model = _pooling_model()
    with torch.no_grad():
        scripted = torch.jit.trace(model, torch.randn(2, 150, 80))
    diarizer = SimpleNamespace(device="cpu", embeddings_model=scripted)

    assert not optimize_cpu_embedding_model(diarizer, use_bf16=False)
    assert diarizer.embeddings_model is scripted


def test_untraceable_model_keeps_eager_module(caplog: pytest.LogCaptureFixture) -> None:
    torch = pytest.importorskip("torch")

    class Untraceable(torch.nn.Module):
        def forward(self, features: torch.Tensor) -> int:
            return int(features.shape[0])

    model = Untraceable().eval()
    diarizer = SimpleNamespace(device="cpu", embeddings_model=model)

    with caplog.at_level(logging.WARNING):
        assert not optimize_cpu_embedding_model(diarizer, use_bf16=False)

    assert diarizer.embeddings_model is model
    assert [record.event_name for record in caplog.records] == [
        "diarization.embedding_optimization_skipped"
    ]
