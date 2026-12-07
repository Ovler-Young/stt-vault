from collections.abc import Callable, Sequence
from typing import Protocol, TypedDict

from stt_vault.core.models.api import JsonValue
from stt_vault.core.models.records import SpeakerSegment

DEFAULT_CLUSTERING_MAX_MEMORY_MB = 512

type VadSegment = tuple[float, float]
type ProviderCentroids = dict[str, Sequence[float]]
type ProviderTimingStats = dict[str, JsonValue]


class AudioFormatError(Exception):
    """Raised when input WAV audio is not 16 kHz mono 16-bit PCM."""


class ProviderDiarizationPayload(TypedDict, total=False):
    raw_segments: list[SpeakerSegment]
    raw_speakers_detected: int
    merged_speakers_detected: int
    merged_segments: list[SpeakerSegment]
    speaker_centroids: ProviderCentroids
    timing_stats: ProviderTimingStats
    vad: list[VadSegment]
    speaker_color_sets: dict[str, dict[str, str]]


class DiarizationProvider(Protocol):
    def diarize(
        self, wav_path: str, *, generate_colors: bool = False
    ) -> ProviderDiarizationPayload | None: ...


DiarizerFactory = Callable[[str], DiarizationProvider]


__all__ = [
    "AudioFormatError",
    "DEFAULT_CLUSTERING_MAX_MEMORY_MB",
    "DiarizationProvider",
    "DiarizerFactory",
    "ProviderCentroids",
    "ProviderDiarizationPayload",
    "ProviderTimingStats",
    "VadSegment",
]
