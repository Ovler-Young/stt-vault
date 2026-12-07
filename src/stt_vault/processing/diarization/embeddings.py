"""ONNX Runtime CAM++ speaker embedding extractor compatible with Senko 192-d centroids."""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

FEATURE_DIM = 80
EMBEDDING_DIM = 192
MIN_TRACED_FRAMES = 3
CPU_BATCH_SIZE = 4
CUDA_BATCH_SIZE = 64
MAX_CPU_INTRA_OP_THREADS = 4

_VALID_DEVICES = frozenset({"auto", "cpu", "cuda", "mps", "coreml"})


def resolve_onnx_providers(
    device: str,
    available_providers: Sequence[str],
) -> tuple[list[str], str]:
    """Map a configured device string onto ordered ONNX Runtime execution providers."""
    requested = device.strip().lower()
    if requested not in _VALID_DEVICES:
        raise ValueError(f"Unsupported diarization device: {device!r}")

    available = set(available_providers)
    if requested == "cpu":
        return ["CPUExecutionProvider"], "cpu"

    if requested == "cuda":
        if "CUDAExecutionProvider" not in available:
            raise RuntimeError("CUDAExecutionProvider is not available in onnxruntime")
        return ["CUDAExecutionProvider", "CPUExecutionProvider"], "cuda"

    if requested == "auto":
        if "CUDAExecutionProvider" in available:
            return ["CUDAExecutionProvider", "CPUExecutionProvider"], "cuda"
        if "CoreMLExecutionProvider" in available:
            return ["CoreMLExecutionProvider", "CPUExecutionProvider"], "coreml"
        return ["CPUExecutionProvider"], "cpu"

    # "mps" or "coreml"
    if "CoreMLExecutionProvider" in available:
        return ["CoreMLExecutionProvider", "CPUExecutionProvider"], "coreml"
    return ["CPUExecutionProvider"], "cpu"


def _preload_cuda_dlls(ort_module: Any) -> None:
    preload = getattr(ort_module, "preload_dlls", None)
    if callable(preload):
        try:
            preload(cuda=True, cudnn=True)
        except Exception as error:
            logger.debug(
                "onnxruntime CUDA DLL preload skipped",
                extra={"event_name": "diarization.cuda_preload_skipped", "error": str(error)},
            )


def _pad_short_fbank(fbank: np.ndarray) -> np.ndarray:
    arr = np.asarray(fbank, dtype=np.float32)
    if arr.ndim != 2 or arr.shape[1] != FEATURE_DIM:
        raise ValueError(f"Expected 2-D Fbank with {FEATURE_DIM} bins, got shape {arr.shape}")
    if arr.shape[0] == 0:
        return np.zeros((MIN_TRACED_FRAMES, FEATURE_DIM), dtype=np.float32)
    if arr.shape[0] < MIN_TRACED_FRAMES:
        return np.pad(arr, ((0, MIN_TRACED_FRAMES - arr.shape[0]), (0, 0)), mode="edge")
    return arr


class CamPlusPlusEmbedder:
    """Extract 192-d speaker embeddings from 80-bin Kaldi Fbank sequences via ONNX Runtime."""

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        device: str = "auto",
        session: Any | None = None,
        batch_size: int | None = None,
        cpu_threads: int | None = None,
    ) -> None:
        self.requested_device = device
        if session is not None:
            self.session = session
            self.effective_device = device.strip().lower() or "cpu"
        else:
            if model_path is None:
                raise ValueError("model_path is required when session is not provided")
            self.session, self.effective_device = self._create_session(
                Path(model_path),
                device=device,
                cpu_threads=cpu_threads,
            )

        if batch_size is not None:
            self.batch_size = max(1, batch_size)
        elif self.effective_device == "cuda":
            self.batch_size = CUDA_BATCH_SIZE
        else:
            self.batch_size = CPU_BATCH_SIZE

        inputs = self.session.get_inputs() if hasattr(self.session, "get_inputs") else ()
        outputs = self.session.get_outputs() if hasattr(self.session, "get_outputs") else ()
        self.input_name = inputs[0].name if inputs else "x"
        self.output_name = outputs[0].name if outputs else "embedding"

    def _create_session(
        self,
        model_path: Path,
        *,
        device: str,
        cpu_threads: int | None,
    ) -> tuple[Any, str]:
        import onnxruntime as ort

        providers, effective_device = resolve_onnx_providers(device, ort.get_available_providers())
        options = ort.SessionOptions()
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        if effective_device == "cpu":
            options.intra_op_num_threads = (
                min(MAX_CPU_INTRA_OP_THREADS, os.cpu_count() or 1)
                if cpu_threads is None
                else max(1, cpu_threads)
            )
        if effective_device == "cuda":
            _preload_cuda_dlls(ort)

        try:
            session = ort.InferenceSession(
                str(model_path),
                sess_options=options,
                providers=providers,
            )
            return session, effective_device
        except Exception as error:
            if device.strip().lower() == "auto" and effective_device != "cpu":
                logger.warning(
                    "Falling back to CPUExecutionProvider for CAM++ embeddings",
                    extra={
                        "event_name": "diarization.onnx_provider_fallback",
                        "requested_device": device,
                        "error_type": error.__class__.__name__,
                    },
                )
                cpu_options = ort.SessionOptions()
                cpu_options.inter_op_num_threads = 1
                cpu_options.intra_op_num_threads = (
                    min(MAX_CPU_INTRA_OP_THREADS, os.cpu_count() or 1)
                    if cpu_threads is None
                    else max(1, cpu_threads)
                )
                cpu_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                session = ort.InferenceSession(
                    str(model_path),
                    sess_options=cpu_options,
                    providers=["CPUExecutionProvider"],
                )
                return session, "cpu"
            raise

    def extract(self, fbanks: Sequence[np.ndarray]) -> np.ndarray:
        """Compute equal-length-batched 192-d embeddings matching Senko's CAM++ post-ReLU output."""
        if not fbanks:
            return np.empty((0, EMBEDDING_DIM), dtype=np.float32)

        prepared = [_pad_short_fbank(fbank) for fbank in fbanks]
        output = np.empty((len(prepared), EMBEDDING_DIM), dtype=np.float32)

        # CAM++ pools statistics over every input frame and the ONNX export takes no padding mask,
        # so each batch holds sequences of a single length. Zero-padding shorter sequences would
        # make an embedding depend on its batch neighbours and on the device's batch size.
        by_length: dict[int, list[int]] = {}
        for idx, frames in enumerate(prepared):
            by_length.setdefault(frames.shape[0], []).append(idx)
        batches = [
            indices[start : start + self.batch_size]
            for _, indices in sorted(by_length.items())
            for start in range(0, len(indices), self.batch_size)
        ]

        for batch_indices in batches:
            batch = np.stack([prepared[idx] for idx in batch_indices])
            raw = np.asarray(
                self.session.run([self.output_name], {self.input_name: batch})[0],
                dtype=np.float32,
            )
            # sherpa-onnx's CAM++ export stops right after the final BatchNorm1d; Senko's
            # DenseLayer adds a trailing ReLU. Clamping at 0 keeps 192-d centroids compatible.
            embeddings = np.maximum(raw, np.float32(0.0), dtype=np.float32)
            if not np.isfinite(embeddings).all():
                raise RuntimeError("Non-finite CAM++ speaker embeddings produced")
            output[batch_indices] = embeddings

        return output


__all__ = [
    "CPU_BATCH_SIZE",
    "CUDA_BATCH_SIZE",
    "CamPlusPlusEmbedder",
    "EMBEDDING_DIM",
    "FEATURE_DIM",
    "MAX_CPU_INTRA_OP_THREADS",
    "MIN_TRACED_FRAMES",
    "resolve_onnx_providers",
]
