import threading
import time
from collections.abc import Mapping, Sequence
from functools import partial
from typing import cast

import numpy as np
from scipy.optimize import linear_sum_assignment

from stt_vault.core.models.api import DiarizationResult, JsonValue
from stt_vault.core.models.records import KnownSpeaker, SpeakerExemplar, SpeakerMatch

from .contracts import DiarizationProvider, DiarizerFactory
from .embeddings import optimize_cpu_embedding_model, warm_accelerator_embedding_model
from .instrumentation import current_rss_mb
from .spectral import (
    DEFAULT_CLUSTERING_MAX_MEMORY_MB,
    install_partial_eigensolver,
    use_spectral_for_all_lengths,
)
from .vad import install_sequence_vad


def _create_senko_diarizer(
    device: str, *, clustering_max_memory_mb: float = DEFAULT_CLUSTERING_MAX_MEMORY_MB
) -> DiarizationProvider:
    if device in {"auto", "cpu"}:
        import torch

        if device == "cpu" or not torch.cuda.is_available():
            torch.backends.nnpack.set_flags(False)
    from senko import Diarizer

    # Senko's own warmup also runs UMAP+HDBSCAN, which STT Vault replaces with spectral clustering.
    diarizer = Diarizer(device=device, warmup=False, quiet=True)
    install_sequence_vad(diarizer)
    optimize_cpu_embedding_model(diarizer)
    warm_accelerator_embedding_model(diarizer)
    install_partial_eigensolver(diarizer)
    use_spectral_for_all_lengths(diarizer, max_memory_mb=clustering_max_memory_mb)
    return diarizer


def senko_diarizer_factory(clustering_max_memory_mb: float) -> DiarizerFactory:
    """Senko factory whose speaker clustering stays within ``clustering_max_memory_mb``."""
    return partial(_create_senko_diarizer, clustering_max_memory_mb=clustering_max_memory_mb)


class DiarizerManager:
    def __init__(
        self,
        *,
        device: str,
        idle_timeout_seconds: int,
        diarizer_factory: DiarizerFactory = _create_senko_diarizer,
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
            provider_result = diarizer.diarize(wav_path, generate_colors=True)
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
        rows, cols = linear_sum_assignment(np.where(eligible, scores, 0.0), maximize=True)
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
