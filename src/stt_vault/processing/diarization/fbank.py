"""Deduplicated Kaldi-compatible 80-bin Fbank feature extraction using NumPy PocketFFT."""

from __future__ import annotations

import os
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from .contracts import VadSegment

SAMPLE_RATE = 16000
WINDOW_SAMPLES = 400
SHIFT_SAMPLES = 160
FFT_SIZE = 512
NUM_MEL_BINS = 80
PREEMPH_COEFF = 0.97
SEGMENT_DURATION_SECONDS = 1.5
SEGMENT_SHIFT_SECONDS = SEGMENT_DURATION_SECONDS / 2.5  # 0.6 s
MAX_FBANK_WORKERS = 4
_PARALLEL_SPEECH_THRESHOLD_SAMPLES = 60 * SAMPLE_RATE
_FLOAT32_EPS = np.float32(np.finfo(np.float32).eps)


def build_kaldi_mel_filterbank(
    *,
    num_bins: int = NUM_MEL_BINS,
    fft_size: int = FFT_SIZE,
    sample_rate: float = SAMPLE_RATE,
    low_freq: float = 20.0,
    high_freq: float = 0.0,
) -> np.ndarray:
    """Construct the triangular Mel filterbank matrix matching Kaldi / torchaudio."""
    num_fft_bins = fft_size // 2
    nyquist = 0.5 * sample_rate
    if high_freq <= 0.0:
        high_freq += nyquist
    fft_bin_width = sample_rate / fft_size
    mel_low = 1127.0 * np.log(1.0 + low_freq / 700.0)
    mel_high = 1127.0 * np.log(1.0 + high_freq / 700.0)
    mel_delta = (mel_high - mel_low) / (num_bins + 1)

    bins = np.zeros((num_fft_bins + 1, num_bins), dtype=np.float32)
    freqs = np.arange(num_fft_bins, dtype=np.float64) * fft_bin_width
    mels = 1127.0 * np.log(1.0 + freqs / 700.0)
    for bin_idx in range(num_bins):
        left_mel = mel_low + bin_idx * mel_delta
        center_mel = mel_low + (bin_idx + 1) * mel_delta
        right_mel = mel_low + (bin_idx + 2) * mel_delta
        up_slope = (mels - left_mel) / (center_mel - left_mel)
        down_slope = (right_mel - mels) / (right_mel - center_mel)
        bins[:num_fft_bins, bin_idx] = np.maximum(0.0, np.minimum(up_slope, down_slope)).astype(
            np.float32
        )
    return bins


def build_povey_window(window_samples: int = WINDOW_SAMPLES) -> np.ndarray:
    """Return the 1-D float32 Povey window matching ``torchaudio.compliance.kaldi``."""
    hann = 0.5 - 0.5 * np.cos(
        2.0 * np.pi * np.arange(window_samples, dtype=np.float64) / (window_samples - 1)
    )
    return (hann**0.85).astype(np.float32)


_MEL_FILTERBANK = build_kaldi_mel_filterbank()
_POVEY_WINDOW = build_povey_window()


def compute_kaldi_fbank(samples: np.ndarray) -> np.ndarray:
    """Compute unnormalized 80-bin Kaldi log-Mel Fbank frames for 16 kHz mono audio."""
    samples_1d = np.ascontiguousarray(samples, dtype=np.float32).reshape(-1)
    if samples_1d.size == 0:
        return np.empty((0, NUM_MEL_BINS), dtype=np.float32)
    if samples_1d.size < WINDOW_SAMPLES:
        padded = np.zeros(WINDOW_SAMPLES, dtype=np.float32)
        padded[: samples_1d.size] = samples_1d
        samples_1d = padded

    frames = np.lib.stride_tricks.sliding_window_view(samples_1d, WINDOW_SAMPLES)[
        ::SHIFT_SAMPLES
    ].astype(np.float32, copy=True)
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] -= PREEMPH_COEFF * frames[:, :-1]
    frames[:, 0] *= 1.0 - PREEMPH_COEFF
    frames *= _POVEY_WINDOW

    spectrum = np.fft.rfft(frames, n=FFT_SIZE, axis=1)
    power = (spectrum.real * spectrum.real + spectrum.imag * spectrum.imag).astype(
        np.float32, copy=False
    )
    mel_energies = np.maximum(power @ _MEL_FILTERBANK, _FLOAT32_EPS)
    return np.log(mel_energies).astype(np.float32, copy=False)


def generate_subsegments(
    vad_segments: Sequence[VadSegment],
    *,
    segment_duration: float = SEGMENT_DURATION_SECONDS,
    shift: float = SEGMENT_SHIFT_SECONDS,
) -> tuple[list[VadSegment], list[int]]:
    """Split VAD speech regions into overlapping 1.5 s windows with 0.6 s stride.

    Every window stays inside its region: the last window ends at the region end, and a region
    shorter than one window becomes a single shorter window rather than borrowing audio from
    before the region, which may belong to another speaker.
    """
    subsegments: list[VadSegment] = []
    region_indices: list[int] = []
    for region_index, (start, end) in enumerate(vad_segments):
        region_start = float(start)
        sub_start = region_start
        region_end = float(end)
        while sub_start + segment_duration < region_end:
            subsegments.append((sub_start, sub_start + segment_duration))
            region_indices.append(region_index)
            sub_start += shift
        if sub_start < region_end:
            sub_start = max(region_start, min(region_end - segment_duration, sub_start))
            subsegments.append((sub_start, region_end))
            region_indices.append(region_index)
    return subsegments, region_indices


def extract_subsegment_fbanks(
    samples: np.ndarray,
    vad_segments: Sequence[VadSegment],
    subsegments: Sequence[VadSegment],
    region_indices: Sequence[int],
    *,
    workers: int | None = None,
) -> list[np.ndarray]:
    """Compute Fbanks once per VAD region and slice + CMN-normalize per subsegment."""
    if len(subsegments) != len(region_indices):
        raise ValueError("subsegments and region_indices must have identical lengths")
    if not subsegments:
        return []

    samples_1d = np.ascontiguousarray(samples, dtype=np.float32).reshape(-1)
    unique_regions = list(dict.fromkeys(region_indices))
    region_bounds: dict[int, tuple[int, int]] = {}
    total_speech_samples = 0
    for region_idx in unique_regions:
        r_start, r_end = vad_segments[region_idx]
        r_s0 = max(0, min(samples_1d.size, int(round(r_start * SAMPLE_RATE))))
        r_s1 = max(r_s0, min(samples_1d.size, int(round(r_end * SAMPLE_RATE))))
        region_bounds[region_idx] = (r_s0, r_s1)
        total_speech_samples += r_s1 - r_s0

    worker_count = (
        min(MAX_FBANK_WORKERS, os.cpu_count() or 1) if workers is None else max(1, workers)
    )
    region_fbanks: dict[int, np.ndarray] = {}

    def _compute_region(region_idx: int) -> tuple[int, np.ndarray]:
        r_s0, r_s1 = region_bounds[region_idx]
        return region_idx, compute_kaldi_fbank(samples_1d[r_s0:r_s1])

    if (
        worker_count > 1
        and len(unique_regions) > 1
        and total_speech_samples >= _PARALLEL_SPEECH_THRESHOLD_SAMPLES
    ):
        with ThreadPoolExecutor(
            max_workers=min(worker_count, len(unique_regions)),
            thread_name_prefix="stt-vault-fbank",
        ) as pool:
            for region_idx, region_fb in pool.map(_compute_region, unique_regions):
                region_fbanks[region_idx] = region_fb
    else:
        for region_idx in unique_regions:
            _, region_fb = _compute_region(region_idx)
            region_fbanks[region_idx] = region_fb

    results: list[np.ndarray] = []
    for (sub_start, sub_end), region_idx in zip(subsegments, region_indices, strict=True):
        s0 = max(0, min(samples_1d.size, int(round(sub_start * SAMPLE_RATE))))
        s1 = max(s0, min(samples_1d.size, int(round(sub_end * SAMPLE_RATE))))
        length = s1 - s0
        if length <= 0:
            results.append(np.empty((0, NUM_MEL_BINS), dtype=np.float32))
            continue

        r_s0, _ = region_bounds[region_idx]
        region_fb = region_fbanks[region_idx]
        n_frames = 1 + (max(WINDOW_SAMPLES, length) - WINDOW_SAMPLES) // SHIFT_SAMPLES
        rel = s0 - r_s0

        if length >= WINDOW_SAMPLES and rel >= 0 and rel % SHIFT_SAMPLES == 0:
            f0 = rel // SHIFT_SAMPLES
            if f0 + n_frames <= region_fb.shape[0]:
                fb = region_fb[f0 : f0 + n_frames].copy()
            else:
                fb = compute_kaldi_fbank(samples_1d[s0:s1])
        else:
            fb = compute_kaldi_fbank(samples_1d[s0:s1])

        if fb.shape[0] > 0:
            fb -= fb.mean(axis=0, keepdims=True)
        results.append(fb)

    return results


__all__ = [
    "FFT_SIZE",
    "MAX_FBANK_WORKERS",
    "NUM_MEL_BINS",
    "PREEMPH_COEFF",
    "SAMPLE_RATE",
    "SEGMENT_DURATION_SECONDS",
    "SEGMENT_SHIFT_SECONDS",
    "SHIFT_SAMPLES",
    "WINDOW_SAMPLES",
    "build_kaldi_mel_filterbank",
    "build_povey_window",
    "compute_kaldi_fbank",
    "extract_subsegment_fbanks",
    "generate_subsegments",
]
