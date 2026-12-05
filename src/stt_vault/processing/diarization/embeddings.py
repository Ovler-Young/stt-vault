"""Faster CPU inference for Senko's CAM++ speaker embedding model.

On CPU, Senko runs CAM++ as an eager PyTorch module. Tracing and freezing it lets TorchScript fold
batch norms and fuse operators, which keeps outputs within ~1e-5 of eager. On CPUs with native
bf16 instructions (AMX or AVX512-BF16) the model additionally runs under bf16 autocast, which
roughly halves embedding time; elsewhere bf16 is emulated and slower, so it stays in fp32.

Tracing records one branch of CAM++'s statistics pooling, which special-cases inputs of a single
frame, so very short batches and any non-finite result fall back to the eager module.
"""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_FEATURE_DIM = 80  # Senko's CAM++ consumes 80-bin fbank frames
_EXAMPLE_SHAPE = (64, 150, _FEATURE_DIM)  # Senko batches 64 windows of 1.5 s (150 frames)
_NATIVE_BF16_FLAGS = frozenset({"amx_bf16", "avx512_bf16"})
# Below this many frames the traced pooling branch can divide by zero; eager handles it.
_MIN_TRACED_FRAMES = 3


def cpu_supports_native_bf16(cpuinfo_path: Path = Path("/proc/cpuinfo")) -> bool:
    try:
        cpuinfo = cpuinfo_path.read_text()
    except OSError:
        return False
    for line in cpuinfo.splitlines():
        if line.startswith("flags"):
            return not _NATIVE_BF16_FLAGS.isdisjoint(line.partition(":")[2].split())
    return False


def optimize_cpu_embedding_model(diarizer: object, *, use_bf16: bool | None = None) -> bool:
    """Replace a CPU Senko diarizer's eager CAM++ module with a frozen TorchScript module."""
    if getattr(diarizer, "device", None) != "cpu":
        return False

    import torch

    model = getattr(diarizer, "embeddings_model", None)
    if not isinstance(model, torch.nn.Module) or isinstance(model, torch.jit.ScriptModule):
        return False

    if use_bf16 is None:
        use_bf16 = cpu_supports_native_bf16()
    try:
        module = _bf16_autocast_module(model) if use_bf16 else model
        module.eval()
        example = torch.randn(*_EXAMPLE_SHAPE)
        with torch.no_grad():
            traced = torch.jit.trace(module, example, check_trace=False)
            optimized = torch.jit.optimize_for_inference(torch.jit.freeze(traced))
            for _ in range(2):  # TorchScript specializes during its first calls
                optimized(example)
    except Exception as error:  # keep Senko's eager model if this torch build cannot trace it
        logger.warning(
            "Keeping eager CAM++ embedding model",
            extra={
                "event_name": "diarization.embedding_optimization_skipped",
                "error_type": error.__class__.__name__,
            },
        )
        return False

    diarizer.embeddings_model = GuardedEmbeddingModel(optimized, model)
    logger.info(
        "Using frozen TorchScript CAM++ embedding model",
        extra={
            "event_name": "diarization.embedding_model_optimized",
            "precision": "bf16" if use_bf16 else "fp32",
        },
    )
    return True


def warm_accelerator_embedding_model(diarizer: object, *, batches: int = 4) -> None:
    """Run Senko's CAM++ warmup batches on CUDA/MPS/CoreML.

    STT Vault constructs Senko with ``warmup=False`` because Senko's warmup also runs UMAP+HDBSCAN
    on 4250 random vectors (10+ s on CPU) for a clustering path STT Vault no longer uses. The CPU
    embedding model is already warmed by ``optimize_cpu_embedding_model``.
    """
    device = getattr(diarizer, "device", None)
    model = getattr(diarizer, "embeddings_model", None)
    if device in (None, "cpu") or model is None:
        return

    import numpy as np

    if device == "coreml":
        batch_size = getattr(diarizer, "coreml_batch_size", 16)
        frames = getattr(diarizer, "coreml_fixed_frames", 150)
        for _ in range(batches):
            dummy = np.random.randn(batch_size, frames, _FEATURE_DIM).astype(np.float32)
            model.predict({"input_features": dummy})
        return

    import torch

    with torch.no_grad():
        for _ in range(batches):
            model(torch.randn(80, 148, _FEATURE_DIM, device=diarizer.torch_device))


class GuardedEmbeddingModel:
    """Run the optimized CAM++ module, using the eager one where tracing is not valid."""

    def __init__(self, optimized: object, eager: object) -> None:
        self.optimized = optimized
        self.eager = eager

    def __call__(self, features):  # noqa: ANN001, ANN204 - torch tensors, imported lazily
        import torch

        if features.shape[-2] >= _MIN_TRACED_FRAMES:
            embeddings = self.optimized(features)
            if bool(torch.isfinite(embeddings).all()):
                return embeddings
        return self.eager(features)


def _bf16_autocast_module(model: object) -> object:
    import torch

    class Bf16Autocast(torch.nn.Module):
        def __init__(self, inner: torch.nn.Module) -> None:
            super().__init__()
            self.inner = inner

        def forward(self, features: torch.Tensor) -> torch.Tensor:
            with torch.autocast("cpu", dtype=torch.bfloat16):
                return self.inner(features).float()

    return Bf16Autocast(model)


__all__ = [
    "GuardedEmbeddingModel",
    "cpu_supports_native_bf16",
    "optimize_cpu_embedding_model",
    "warm_accelerator_embedding_model",
]
