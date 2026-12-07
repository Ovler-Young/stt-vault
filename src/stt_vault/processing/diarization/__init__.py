import math
import os
import threading
import time
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, cast

from stt_vault.core.models.api import DiarizationResult, JsonValue
from stt_vault.core.models.records import KnownSpeaker, SpeakerExemplar, SpeakerMatch

from .contracts import (
    DEFAULT_CLUSTERING_MAX_MEMORY_MB,
    DiarizationProvider,
    DiarizerFactory,
)
from .contracts import AudioFormatError as AudioFormatError
from .instrumentation import current_rss_mb
from .native import NativeOnnxDiarizer, resolve_native_diarizer_bin

# Kept as an attribute for test monkeypatching without eagerly importing numpy-backed .pipeline.
OnnxDiarizer: Any | None = None


def _create_onnx_diarizer(
    device: str,
    *,
    clustering_max_memory_mb: float = DEFAULT_CLUSTERING_MAX_MEMORY_MB,
    models_dir: Path | None = None,
) -> DiarizationProvider:
    if OnnxDiarizer is not None:
        return cast(
            DiarizationProvider,
            OnnxDiarizer(
                device=device,
                clustering_max_memory_mb=clustering_max_memory_mb,
                models_dir=models_dir,
            ),
        )
    backend = os.environ.get("DIARIZATION_BACKEND", "").strip().lower()
    if backend != "python" and device.strip().lower() != "cuda":
        binary_path = resolve_native_diarizer_bin()
        if binary_path is not None:
            return NativeOnnxDiarizer(
                device=device,
                clustering_max_memory_mb=clustering_max_memory_mb,
                models_dir=models_dir,
                binary_path=binary_path,
            )
    from .pipeline import OnnxDiarizer as PythonOnnxDiarizer

    return cast(
        DiarizationProvider,
        PythonOnnxDiarizer(
            device=device,
            clustering_max_memory_mb=clustering_max_memory_mb,
            models_dir=models_dir,
        ),
    )


def onnx_diarizer_factory(
    clustering_max_memory_mb: float,
    *,
    models_dir: Path | None = None,
) -> DiarizerFactory:
    """Return an ONNX diarizer factory bounded by ``clustering_max_memory_mb``."""
    return partial(
        _create_onnx_diarizer,
        clustering_max_memory_mb=clustering_max_memory_mb,
        models_dir=models_dir,
    )


class DiarizerManager:
    def __init__(
        self,
        *,
        device: str,
        idle_timeout_seconds: int,
        diarizer_factory: DiarizerFactory = _create_onnx_diarizer,
    ) -> None:
        self.device = device
        self.idle_timeout_seconds = idle_timeout_seconds
        self.diarizer_factory = diarizer_factory
        self._lock = threading.Lock()
        self._diarizer: DiarizationProvider | None = None
        self._last_used = 0.0
        self._resource_stats: dict[str, dict[str, float | int | None]] = {}

    def diarize(self, wav_path: str) -> DiarizationResult | None:
        with self._lock:
            self._resource_stats = {}
            diarizer = self._get_or_create()
            result: DiarizationResult | None = None
            rss_before = current_rss_mb()
            start = time.perf_counter()
            provider_result = diarizer.diarize(wav_path, generate_colors=False)
            elapsed = time.perf_counter() - start
            if provider_result is not None:
                result = _validate_provider_result(provider_result)
                timing_stats = dict(result.timing_stats)
                timing_stats["manager_diarize_wall_time"] = round(elapsed, 3)
                timing_stats["manager_rss_mb_before"] = rss_before
                timing_stats["manager_rss_mb_after"] = current_rss_mb()
                timing_stats["senko_resource_stats"] = cast(JsonValue, self._resource_stats)
                result = result.model_copy(update={"timing_stats": timing_stats})
            self._last_used = time.monotonic()
            return result

    def maybe_unload(self) -> None:
        with self._lock:
            if self._diarizer is None:
                return
            idle_for = time.monotonic() - self._last_used
            if idle_for >= self.idle_timeout_seconds:
                self._diarizer = None

    def _get_or_create(self) -> DiarizationProvider:
        if self._diarizer is None:
            rss_before = current_rss_mb()
            start = time.perf_counter()
            self._diarizer = self.diarizer_factory(self.device)
            self._last_used = time.monotonic()
            self._resource_stats["load_diarizer"] = {
                "wall_time": round(time.perf_counter() - start, 3),
                "rss_mb_before": rss_before,
                "rss_mb_after": current_rss_mb(),
            }
        return self._diarizer


def serialize_centroids(centroids: Mapping[str, Sequence[float]]) -> dict[str, list[float]]:
    serialized: dict[str, list[float]] = {}
    for speaker, centroid in centroids.items():
        if hasattr(centroid, "tolist"):
            serialized[speaker] = [float(value) for value in centroid.tolist()]
        else:
            serialized[speaker] = [float(value) for value in centroid]
    return serialized


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    dot = 0.0
    left_sq = 0.0
    right_sq = 0.0
    for a, b in zip(left, right, strict=True):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        left_sq += fa * fa
        right_sq += fb * fb
    denominator = math.sqrt(left_sq) * math.sqrt(right_sq)
    if denominator == 0.0:
        return 0.0
    return dot / denominator


def _linear_sum_assignment_max(weights: Sequence[Sequence[float]]) -> tuple[list[int], list[int]]:
    """Exact maximum-weight bipartite matching (Hungarian algorithm) without SciPy."""
    n_rows = len(weights)
    n_cols = len(weights[0]) if n_rows > 0 else 0
    if n_rows == 0 or n_cols == 0:
        return [], []

    transposed = n_rows > n_cols
    if transposed:
        matrix = [[-float(weights[c][r]) for c in range(n_rows)] for r in range(n_cols)]
        m_rows, m_cols = n_cols, n_rows
    else:
        matrix = [[-float(weights[r][c]) for c in range(n_cols)] for r in range(n_rows)]
        m_rows, m_cols = n_rows, n_cols

    inf = float("inf")
    u = [0.0] * (m_rows + 1)
    v = [0.0] * (m_cols + 1)
    p = [0] * (m_cols + 1)
    way = [0] * (m_cols + 1)

    for i in range(1, m_rows + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (m_cols + 1)
        used = [False] * (m_cols + 1)
        row_costs = matrix[i - 1]
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            cost_i0 = matrix[i0 - 1] if i0 > 0 else row_costs
            for j in range(1, m_cols + 1):
                if not used[j]:
                    cur = cost_i0[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m_cols + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break

    pairs: list[tuple[int, int]] = []
    for j in range(1, m_cols + 1):
        if p[j] != 0:
            row_idx = p[j] - 1
            col_idx = j - 1
            pairs.append((col_idx, row_idx) if transposed else (row_idx, col_idx))
    pairs.sort()
    return [row for row, _ in pairs], [col for _, col in pairs]


def confirmed_local_speakers(
    asset_id: str,
    centroids: Mapping[str, Sequence[float]],
    exemplars: Sequence[SpeakerExemplar],
) -> dict[str, str]:
    """Local speakers a user confirmed in this asset, if diarization still yields that voice.

    A re-run can renumber local speakers; an exemplar only pins its label while the asset still
    has the same centroid under it. Stale exemplars keep serving as reference voices.
    """
    confirmed: dict[str, str] = {}
    for exemplar in exemplars:
        centroid = centroids.get(exemplar["local_speaker"])
        if (
            exemplar["asset_id"] == asset_id
            and centroid is not None
            and len(centroid) == len(exemplar["centroid"])
            and all(
                abs(float(left) - float(right)) <= 1e-6
                for left, right in zip(centroid, exemplar["centroid"], strict=True)
            )
        ):
            confirmed[exemplar["local_speaker"]] = exemplar["speaker_id"]
    return confirmed


def match_speakers(
    centroids: dict[str, list[float]],
    known_speakers: list[KnownSpeaker],
    threshold: float,
    *,
    exemplars: Sequence[SpeakerExemplar] = (),
    confirmed: Mapping[str, str] | None = None,
) -> dict[str, SpeakerMatch]:
    """Match an asset's local speakers to known speakers.

    ``confirmed`` maps local speakers a user labelled in this asset to their known speaker; those
    stay pinned. Every other local speaker is scored against each remaining known speaker's saved
    centroid and confirmed exemplars (best match wins, so one speaker can be recognized across
    different microphones), and known speakers are assigned one-to-one so two people in the same
    recording cannot both be labelled as the same person.
    """
    known_by_id = {known["id"]: known for known in known_speakers}
    matches: dict[str, SpeakerMatch] = {}
    for local_speaker, speaker_id in (confirmed or {}).items():
        known = known_by_id.get(speaker_id)
        if local_speaker in centroids and known is not None:
            matches[local_speaker] = {
                "speaker_id": speaker_id,
                "display_name": known["display_name"],
                "score": 1.0,
            }

    taken = {match["speaker_id"] for match in matches.values()}
    candidates = [known for known in known_speakers if known["id"] not in taken]
    open_locals = [local for local in centroids if local not in matches]
    if candidates and open_locals:
        references: dict[str, list[list[float]]] = {
            known["id"]: [known["centroid"]] for known in candidates
        }
        for exemplar in exemplars:
            if exemplar["speaker_id"] in references:
                references[exemplar["speaker_id"]].append(exemplar["centroid"])
        scores = [
            [
                max(
                    (
                        cosine_similarity(centroids[local], reference)
                        for reference in references[known["id"]]
                        if len(reference) == len(centroids[local])
                    ),
                    default=float("-inf"),
                )
                for known in candidates
            ]
            for local in open_locals
        ]
        assignment_weights = [
            [score if score >= threshold else 0.0 for score in row] for row in scores
        ]
        rows, cols = _linear_sum_assignment_max(assignment_weights)
        for row, col in zip(rows, cols, strict=True):
            if scores[row][col] >= threshold:
                known = candidates[col]
                matches[open_locals[row]] = {
                    "speaker_id": known["id"],
                    "display_name": known["display_name"],
                    "score": float(scores[row][col]),
                }

    return {
        local_speaker: matches.get(
            local_speaker,
            {"speaker_id": local_speaker, "display_name": local_speaker, "score": None},
        )
        for local_speaker in centroids
    }


def _coerce_centroid_vector(centroid: object) -> list[float]:
    if isinstance(centroid, str | bytes | bytearray):
        raise ValueError("Diarization provider returned invalid speaker centroid")
    if hasattr(centroid, "ndim") and hasattr(centroid, "tolist"):
        if getattr(centroid, "ndim", None) != 1:
            raise ValueError("Diarization provider returned invalid speaker centroid")
        values = centroid.tolist()
    elif isinstance(centroid, Sequence):
        values = list(centroid)
    else:
        raise ValueError("Diarization provider returned invalid speaker centroid")

    converted: list[float] = []
    for item in values:
        if isinstance(item, bool) or not isinstance(item, int | float):
            raise ValueError("Diarization provider returned invalid speaker centroid")
        value = float(item)
        if not math.isfinite(value):
            raise ValueError("Diarization provider returned invalid speaker centroid")
        converted.append(value)
    return converted


def _validated_provider_centroids(value: object) -> dict[str, list[float]]:
    if not isinstance(value, Mapping):
        raise ValueError("Diarization provider returned invalid speaker centroids")
    centroids: dict[str, list[float]] = {}
    for speaker, centroid in value.items():
        if not isinstance(speaker, str):
            raise ValueError("Diarization provider returned invalid speaker centroid")
        centroids[speaker] = _coerce_centroid_vector(centroid)
    return centroids


def _validate_provider_result(provider_result: object) -> DiarizationResult:
    if not isinstance(provider_result, Mapping):
        raise ValueError("Diarization provider returned a non-object result")
    typed_centroids = _validated_provider_centroids(provider_result.get("speaker_centroids", {}))
    return DiarizationResult.model_validate(
        {
            "raw_segments": provider_result.get("raw_segments"),
            "vad": provider_result.get("vad"),
            "merged_segments": provider_result.get("merged_segments"),
            "speaker_centroids": serialize_centroids(typed_centroids),
            "timing_stats": provider_result.get("timing_stats"),
        }
    )
