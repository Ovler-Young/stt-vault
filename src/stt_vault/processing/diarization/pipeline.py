"""Self-contained ONNX speaker diarization pipeline replacing Senko."""

from __future__ import annotations

import time
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from stt_vault.core.models.api import JsonValue
from stt_vault.core.models.records import SpeakerSegment

from .contracts import ProviderDiarizationPayload, VadSegment
from .embeddings import CamPlusPlusEmbedder
from .fbank import SAMPLE_RATE, extract_subsegment_fbanks, generate_subsegments
from .models import CAMPPLUS_MODEL, SILERO_VAD_MODEL, resolve_model_path
from .spectral import DEFAULT_CLUSTERING_MAX_MEMORY_MB, create_spectral_clustering
from .vad import SileroOnnxVad

_MERGE_MAX_GAP_SECONDS = 4.0
_MIN_MERGED_SEGMENT_SECONDS = 0.78


class AudioFormatError(Exception):
    """Raised when input WAV audio is not 16 kHz mono 16-bit PCM."""


def load_wav_16k_mono(wav_path: str | Path) -> np.ndarray:
    """Validate and decode a 16 kHz mono 16-bit PCM WAV file into float32 ``[-1, 1]``."""
    path = Path(wav_path)
    with wave.open(str(path), "rb") as wav_file:
        channels = wav_file.getnchannels()
        sample_rate = wav_file.getframerate()
        sampwidth = wav_file.getsampwidth()
        n_frames = wav_file.getnframes()
        if channels != 1 or sample_rate != SAMPLE_RATE or sampwidth != 2:
            raise AudioFormatError(
                f"Audio file must be 16kHz mono 16-bit WAV format. "
                f"Current: {sample_rate}Hz, {channels} channel(s), {sampwidth * 8}-bit"
            )
        pcm_bytes = wav_file.readframes(n_frames)
    if not pcm_bytes:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / np.float32(32768.0)


def _merge_segments(segments: list[SpeakerSegment]) -> list[SpeakerSegment]:
    """Merge short pauses per speaker and drop micro-turns <= 0.78 s."""
    copied: list[SpeakerSegment] = [
        {"speaker": str(seg["speaker"]), "start": float(seg["start"]), "end": float(seg["end"])}
        for seg in segments
    ]
    merged: list[SpeakerSegment] = []
    current: SpeakerSegment | None = None
    for segment in copied:
        if current is None:
            current = segment
        elif (
            current["speaker"] == segment["speaker"]
            and segment["start"] - current["end"] <= _MERGE_MAX_GAP_SECONDS
        ):
            current["end"] = segment["end"]
        else:
            merged.append(current)
            current = segment
    if current is not None:
        merged.append(current)

    index = 0
    while index < len(merged):
        segment = merged[index]
        if segment["end"] - segment["start"] <= _MIN_MERGED_SEGMENT_SECONDS:
            if 0 < index < len(merged) - 1:
                prev_segment = merged[index - 1]
                next_segment = merged[index + 1]
                if prev_segment["speaker"] == next_segment["speaker"]:
                    prev_segment["end"] = next_segment["end"]
                    merged.pop(index + 1)
            merged.pop(index)
        else:
            index += 1
    return merged


def _build_speaker_outputs(
    embeddings: np.ndarray,
    subsegments: list[VadSegment],
    labels: np.ndarray,
) -> tuple[list[SpeakerSegment], list[SpeakerSegment], dict[str, np.ndarray]]:
    unique_labels = np.unique(labels)
    remapped = np.zeros(len(labels), dtype=int)
    for idx, value in enumerate(unique_labels):
        remapped[labels == value] = idx

    centroids: dict[str, np.ndarray] = {}
    for speaker_idx in range(len(unique_labels)):
        speaker_mask = remapped == speaker_idx
        speaker_id = f"SPEAKER_{speaker_idx + 1:02d}"
        centroids[speaker_id] = np.mean(embeddings[speaker_mask], axis=0)

    raw_segments: list[SpeakerSegment] = []
    for idx, ((sub_start, sub_end), label) in enumerate(zip(subsegments, remapped, strict=True)):
        seg_st = max(0.0, float(sub_start))
        seg_ed = max(0.0, float(sub_end))
        speaker_id = f"SPEAKER_{int(label) + 1:02d}"
        if idx == 0:
            raw_segments.append({"speaker": speaker_id, "start": seg_st, "end": seg_ed})
        elif speaker_id == raw_segments[-1]["speaker"]:
            if seg_st > raw_segments[-1]["end"]:
                raw_segments.append({"speaker": speaker_id, "start": seg_st, "end": seg_ed})
            else:
                raw_segments[-1]["end"] = seg_ed
        else:
            if seg_st < raw_segments[-1]["end"]:
                midpoint = max(0.0, (raw_segments[-1]["end"] + seg_st) / 2.0)
                raw_segments[-1]["end"] = midpoint
                seg_st = midpoint
            raw_segments.append({"speaker": speaker_id, "start": seg_st, "end": seg_ed})

    merged_segments = _merge_segments(raw_segments)

    speaker_times: dict[str, float] = {}
    for segment in raw_segments:
        speaker = segment["speaker"]
        speaker_times[speaker] = speaker_times.get(speaker, 0.0) + (
            segment["end"] - segment["start"]
        )
    sorted_speakers = sorted(speaker_times.items(), key=lambda item: item[1], reverse=True)
    speaker_mapping = {
        old_speaker: f"SPEAKER_{new_idx:02d}"
        for new_idx, (old_speaker, _) in enumerate(sorted_speakers, 1)
    }

    for segment in raw_segments:
        segment["speaker"] = speaker_mapping[segment["speaker"]]
    for segment in merged_segments:
        segment["speaker"] = speaker_mapping[segment["speaker"]]
    reordered_centroids = {
        speaker_mapping[old_speaker]: centroids[old_speaker]
        for old_speaker in speaker_mapping
        if old_speaker in centroids
    }
    return raw_segments, merged_segments, reordered_centroids


class OnnxDiarizer:
    """Speaker diarizer built on Silero sequence ONNX, Kaldi Fbank, CAM++ ONNX, and spectral."""

    def __init__(
        self,
        *,
        device: str = "auto",
        clustering_max_memory_mb: float = DEFAULT_CLUSTERING_MAX_MEMORY_MB,
        models_dir: Path | None = None,
        vad: Any | None = None,
        embedder: Any | None = None,
        clustering: Callable[[np.ndarray], np.ndarray] | None = None,
    ) -> None:
        self.device = device
        self.clustering_max_memory_mb = clustering_max_memory_mb
        self.models_dir = models_dir

        if vad is None:
            vad_path = resolve_model_path(SILERO_VAD_MODEL, models_dir=models_dir)
            vad = SileroOnnxVad(vad_path)
        self.vad = vad

        if embedder is None:
            cam_path = resolve_model_path(CAMPPLUS_MODEL, models_dir=models_dir)
            embedder = CamPlusPlusEmbedder(cam_path, device=device)
        self.embedder = embedder

        if clustering is None:
            clustering = create_spectral_clustering(max_memory_mb=clustering_max_memory_mb)
        self.clustering = clustering

    def diarize(
        self, wav_path: str, *, generate_colors: bool = False
    ) -> ProviderDiarizationPayload | None:
        del generate_colors
        total_start = time.perf_counter()
        samples = load_wav_16k_mono(wav_path)

        t0 = time.perf_counter()
        vad_segments = self.vad.detect(samples)
        vad_time = round(time.perf_counter() - t0, 2)
        if not vad_segments:
            return None

        t0 = time.perf_counter()
        subsegments, region_indices = generate_subsegments(vad_segments)
        fbanks = extract_subsegment_fbanks(samples, vad_segments, subsegments, region_indices)
        fbank_time = round(time.perf_counter() - t0, 2)

        t0 = time.perf_counter()
        embeddings = self.embedder.extract(fbanks)
        embeddings_time = round(time.perf_counter() - t0, 2)

        t0 = time.perf_counter()
        labels = np.asarray(self.clustering(embeddings))
        raw_segments, merged_segments, centroids = _build_speaker_outputs(
            embeddings, subsegments, labels
        )
        clustering_time = round(time.perf_counter() - t0, 2)

        total_time = round(time.perf_counter() - total_start, 2)
        timing_stats: dict[str, JsonValue] = {
            "vad_time": vad_time,
            "fbank_time": fbank_time,
            "embeddings_time": embeddings_time,
            "clustering_time": clustering_time,
            "total_time": total_time,
        }
        return {
            "raw_segments": raw_segments,
            "raw_speakers_detected": len({segment["speaker"] for segment in raw_segments}),
            "merged_speakers_detected": len({segment["speaker"] for segment in merged_segments}),
            "merged_segments": merged_segments,
            "speaker_centroids": centroids,
            "timing_stats": timing_stats,
            "vad": vad_segments,
        }


__all__ = ["AudioFormatError", "OnnxDiarizer", "load_wav_16k_mono"]
