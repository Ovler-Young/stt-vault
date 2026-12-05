import logging
from types import SimpleNamespace

import numpy as np
import pytest

from stt_vault.processing.diarization.embeddings import warm_accelerator_embedding_model
from stt_vault.processing.diarization.spectral import (
    MAX_SPEAKERS,
    MIN_CHUNK_EMBEDDINGS,
    ChunkedSpectralClustering,
    max_embeddings_for_memory,
    use_spectral_for_all_lengths,
)


class RecordingClustering:
    """Stand-in for Senko's CommonClustering: labels points by their nearest of a few centers."""

    def __init__(self, centers: np.ndarray) -> None:
        self.cluster = SimpleNamespace(max_num_spks=15)
        self.centers = centers
        self.calls: list[int] = []

    def __call__(self, embeddings: np.ndarray) -> np.ndarray:
        self.calls.append(embeddings.shape[0])
        return np.argmax(embeddings @ self.centers.T, axis=1) * 10  # non-contiguous labels


def _speakers(count: int, seed: int = 0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    centers = rng.normal(size=(3, 16))
    truth = rng.integers(0, 3, count)
    return centers[truth] + 0.1 * rng.normal(size=(count, 16)), truth, centers


def test_routing_sends_every_length_through_spectral_with_wider_speaker_search() -> None:
    clustering = RecordingClustering(np.eye(4))
    diarizer = SimpleNamespace(spectral_cluster=clustering, umap_hdbscan_cluster=object())

    assert use_spectral_for_all_lengths(diarizer, max_memory_mb=64)

    assert diarizer.umap_hdbscan_cluster is diarizer.spectral_cluster
    assert isinstance(diarizer.spectral_cluster, ChunkedSpectralClustering)
    assert diarizer.spectral_cluster.max_points == max_embeddings_for_memory(64)
    assert diarizer.spectral_cluster.cluster is clustering.cluster
    assert clustering.cluster.max_num_spks == MAX_SPEAKERS == 30


def test_routing_keeps_senko_selection_when_clusterers_changed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    long_path = object()
    diarizer = SimpleNamespace(spectral_cluster=object(), umap_hdbscan_cluster=long_path)

    with caplog.at_level(logging.WARNING):
        assert not use_spectral_for_all_lengths(diarizer)

    assert diarizer.umap_hdbscan_cluster is long_path
    assert caplog.records[0].event_name == "diarization.spectral_routing_skipped"


def test_memory_budget_sets_the_largest_spectral_problem() -> None:
    # Peak use is ~17 bytes per embedding pair: 512 MiB fits ~5,600 windows, 4x memory 2x windows.
    assert max_embeddings_for_memory(512) == 5619
    assert max_embeddings_for_memory(2048) == 2 * 5619 + 1
    assert max_embeddings_for_memory(0.1) == MIN_CHUNK_EMBEDDINGS


def test_chunked_clustering_passes_small_problems_through() -> None:
    embeddings, _, centers = _speakers(50)
    clustering = RecordingClustering(centers)

    labels = ChunkedSpectralClustering(clustering, max_points=50)(embeddings)

    assert clustering.calls == [50]
    np.testing.assert_array_equal(labels, clustering(embeddings))


def test_chunked_clustering_labels_every_window_and_rejoins_speakers_across_chunks() -> None:
    embeddings, truth, centers = _speakers(1000, seed=1)
    clustering = RecordingClustering(centers)

    labels = ChunkedSpectralClustering(clustering, max_points=300)(embeddings)

    assert clustering.calls == [250, 250, 250, 250]
    assert len(np.unique(labels)) == 3
    for speaker in range(3):
        assert len(np.unique(labels[truth == speaker])) == 1


def test_chunk_clusters_below_the_merge_threshold_stay_apart() -> None:
    embeddings, truth, centers = _speakers(600, seed=2)
    clustering = RecordingClustering(centers)
    clustering.mer_cos = 0.9999999

    labels = ChunkedSpectralClustering(clustering, max_points=200)(embeddings)

    assert len(np.unique(labels)) == 9  # three speakers in each of three chunks


def test_accelerator_warmup_runs_senko_sized_batches() -> None:
    torch = pytest.importorskip("torch")
    shapes: list[tuple[int, ...]] = []
    diarizer = SimpleNamespace(
        device="mps",
        torch_device=torch.device("cpu"),
        embeddings_model=lambda batch: shapes.append(tuple(batch.shape)),
    )

    warm_accelerator_embedding_model(diarizer)

    assert shapes == [(80, 148, 80)] * 4


def test_coreml_warmup_uses_fixed_model_shape() -> None:
    shapes: list[tuple[int, ...]] = []
    model = SimpleNamespace(predict=lambda inputs: shapes.append(inputs["input_features"].shape))
    diarizer = SimpleNamespace(
        device="coreml", embeddings_model=model, coreml_batch_size=16, coreml_fixed_frames=150
    )

    warm_accelerator_embedding_model(diarizer, batches=2)

    assert shapes == [(16, 150, 80)] * 2


def test_cpu_warmup_is_left_to_embedding_optimization() -> None:
    def fail(_batch: object) -> None:
        raise AssertionError("CPU model should not be warmed here")

    warm_accelerator_embedding_model(SimpleNamespace(device="cpu", embeddings_model=fail))
