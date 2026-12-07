import numpy as np

from stt_vault.processing.diarization.fbank import (
    NUM_MEL_BINS,
    SAMPLE_RATE,
    build_kaldi_mel_filterbank,
    build_povey_window,
    compute_kaldi_fbank,
    extract_subsegment_fbanks,
    generate_subsegments,
)


def test_mel_filterbank_and_povey_window_shapes() -> None:
    mel = build_kaldi_mel_filterbank()
    povey = build_povey_window()

    assert mel.shape == (257, NUM_MEL_BINS)
    assert mel.dtype == np.float32
    assert np.all(mel >= 0.0)
    assert np.all(mel[-1, :] == 0.0)
    assert povey.shape == (400,)
    assert povey[0] == 0.0 and povey[-1] == 0.0


def test_compute_kaldi_fbank_handles_empty_short_and_standard_audio() -> None:
    assert compute_kaldi_fbank(np.empty(0, dtype=np.float32)).shape == (0, NUM_MEL_BINS)

    short = compute_kaldi_fbank(np.ones(100, dtype=np.float32) * 0.1)
    assert short.shape == (1, NUM_MEL_BINS)
    assert np.isfinite(short).all()

    rng = np.random.default_rng(0)
    signal = (0.2 * rng.standard_normal(SAMPLE_RATE)).astype(np.float32)
    full = compute_kaldi_fbank(signal)
    assert full.shape == (98, NUM_MEL_BINS)
    assert full.dtype == np.float32
    assert np.isfinite(full).all()


def test_generate_subsegments_splits_long_regions_and_keeps_short_regions_in_bounds() -> None:
    subsegments, region_indices = generate_subsegments([(0.2, 0.9), (2.0, 5.0)])

    assert subsegments[0] == (0.2, 0.9)
    assert region_indices[0] == 0
    assert subsegments[1] == (2.0, 3.5)
    assert subsegments[2] == (2.6, 4.1)
    assert all(idx == 1 for idx in region_indices[1:])


def test_short_region_window_does_not_reach_into_preceding_speech() -> None:
    # Speaker A talks until 10.0 s; speaker B answers briefly at 10.2-10.9 s.
    subsegments, region_indices = generate_subsegments([(8.0, 10.0), (10.2, 10.9)])

    short_windows = [
        window for window, region in zip(subsegments, region_indices, strict=True) if region == 1
    ]
    assert short_windows == [(10.2, 10.9)]
    assert subsegments[region_indices.index(0) : region_indices.index(1)][-1] == (8.5, 10.0)


def test_deduplicated_region_fbank_matches_direct_per_subsegment_extraction() -> None:
    rng = np.random.default_rng(42)
    t = np.arange(SAMPLE_RATE * 6, dtype=np.float32) / SAMPLE_RATE
    audio = (0.3 * np.sin(2 * np.pi * 220 * t) + 0.05 * rng.standard_normal(t.size)).astype(
        np.float32
    )
    vad_segments = [(0.512, 3.84), (4.096, 5.888)]
    subsegments, region_indices = generate_subsegments(vad_segments)

    dedup = extract_subsegment_fbanks(audio, vad_segments, subsegments, region_indices, workers=1)
    parallel = extract_subsegment_fbanks(
        audio, vad_segments, subsegments, region_indices, workers=2
    )

    assert len(dedup) == len(subsegments)
    for (start, end), actual, par in zip(subsegments, dedup, parallel, strict=True):
        s0 = int(round(start * SAMPLE_RATE))
        s1 = int(round(end * SAMPLE_RATE))
        direct = compute_kaldi_fbank(audio[s0:s1])
        direct -= direct.mean(axis=0, keepdims=True)
        np.testing.assert_allclose(actual, direct, atol=1e-5, rtol=0)
        np.testing.assert_array_equal(actual, par)
