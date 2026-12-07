import threading
import time
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import cast

import numpy as np

from stt_vault.core.models.api import DiarizationResult, JsonValue
from stt_vault.core.models.records import KnownSpeaker, SpeakerExemplar, SpeakerMatch

from .contracts import DiarizationProvider, DiarizerFactory
from .instrumentation import current_rss_mb
from .pipeline import OnnxDiarizer
from .spectral import DEFAULT_CLUSTERING_MAX_MEMORY_MB


def _create_onnx_diarizer(
    device: str,
    *,
    clustering_max_memory_mb: float = DEFAULT_CLUSTERING_MAX_MEMORY_MB,
    models_dir: Path | None = None,
) -> DiarizationProvider:
    return OnnxDiarizer(
        device=device,
        clustering_max_memory_mb=clustering_max_memory_mb,
        models_dir=models_dir,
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


def serialize_centroids(centroids: dict[str, np.ndarray]) -> dict[str, list[float]]:
    return {speaker: centroid.astype(float).tolist() for speaker, centroid in centroids.items()}


def cosine_similarity(left: list[float], right: list[float]) -> float:
    left_array = np.asarray(left, dtype=np.float32)
    right_array = np.asarray(right, dtype=np.float32)
    denominator = np.linalg.norm(left_array) * np.linalg.norm(right_array)
    if denominator == 0:
        return 0.0
    return float(np.dot(left_array, right_array) / denominator)


def _linear_sum_assignment_max(weights: np.ndarray) -> tuple[list[int], list[int]]:
    """Solve exact maximum-weight rectangular assignment via the Hungarian algorithm."""
    arr = np.asarray(weights, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2-D weight matrix, got {arr.ndim}-D")
    n_rows, n_cols = arr.shape
    if n_rows == 0 or n_cols == 0:
        return [], []
    if not np.all(np.isfinite(arr)):
        raise ValueError("Weight matrix must contain only finite values")

    transposed = n_rows > n_cols
    cost_arr = -arr.T if transposed else -arr
    m_rows, m_cols = cost_arr.shape
    matrix: list[list[float]] = cost_arr.tolist()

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
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            row_costs = matrix[i0 - 1]
            for j in range(1, m_cols + 1):
                if not used[j]:
                    cur = row_costs[j - 1] - u[i0] - v[j]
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
    centroids: Mapping[str, list[float]],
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
            and np.allclose(centroid, exemplar["centroid"], rtol=0.0, atol=1e-6)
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
        scores = np.array(
            [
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
        )
        eligible = scores >= threshold
        rows, cols = _linear_sum_assignment_max(np.where(eligible, scores, 0.0))
        for row, col in zip(rows, cols, strict=True):
            if eligible[row, col]:
                known = candidates[col]
                matches[open_locals[row]] = {
                    "speaker_id": known["id"],
                    "display_name": known["display_name"],
                    "score": float(scores[row, col]),
                }

    return {
        local_speaker: matches.get(
            local_speaker,
            {"speaker_id": local_speaker, "display_name": local_speaker, "score": None},
        )
        for local_speaker in centroids
    }


def _validated_provider_centroids(value: object) -> dict[str, np.ndarray]:
    if not isinstance(value, Mapping):
        raise ValueError("Diarization provider returned invalid speaker centroids")
    centroids: dict[str, np.ndarray] = {}
    for speaker, centroid in value.items():
        if not isinstance(speaker, str) or not isinstance(centroid, np.ndarray):
            raise ValueError("Diarization provider returned invalid speaker centroid")
        if centroid.ndim != 1 or not np.issubdtype(centroid.dtype, np.number):
            raise ValueError("Diarization provider returned invalid speaker centroid")
        centroids[speaker] = centroid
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
