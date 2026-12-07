from types import SimpleNamespace

import numpy as np

from stt_vault.processing.diarization.spectral import (
    MAX_SPEAKERS,
    MIN_CHUNK_EMBEDDINGS,
    ChunkedSpectralClustering,
    SpectralClusterer,
    create_spectral_clustering,
    kmeans_plus_plus,
    max_embeddings_for_memory,
)


class RecordingClustering:
    """Stand-in clusterer: labels points by their nearest of a few centers."""

    def __init__(self, centers: np.ndarray) -> None:
        self.cluster = SimpleNamespace(max_num_spks=15)
        self.centers = centers
        self.calls: list[int] = []

    def __call__(self, embeddings: np.ndarray) -> np.ndarray:
        self.calls.append(embeddings.shape[0])
        return np.argmax(embeddings @ self.centers.T, axis=1) * 10


def _speakers(
    count: int, seed: int = 0, *, n_speakers: int = 3
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    centers = rng.normal(size=(n_speakers, 32))
    centers /= np.linalg.norm(centers, axis=1, keepdims=True)
    truth = rng.integers(0, n_speakers, count)
    return centers[truth] + 0.08 * rng.normal(size=(count, 32)), truth, centers


def test_create_spectral_clustering_bounds_memory_and_speakers() -> None:
    clustering = create_spectral_clustering(max_memory_mb=64)

    assert isinstance(clustering, ChunkedSpectralClustering)
    assert clustering.max_points == max_embeddings_for_memory(64)
    assert isinstance(clustering.cluster, SpectralClusterer)
    assert clustering.cluster.max_num_spks == MAX_SPEAKERS == 30


def test_memory_budget_sets_the_largest_spectral_problem() -> None:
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
    embeddings, _, centers = _speakers(600, seed=2)
    clustering = RecordingClustering(centers)
    clustering.mer_cos = 0.9999999

    labels = ChunkedSpectralClustering(clustering, max_points=200)(embeddings)

    assert len(np.unique(labels)) == 9


def test_kmeans_plus_plus_and_spectral_clusterer_separate_synthetic_speakers() -> None:
    points = np.vstack(
        [
            np.array([[0.0, 0.0], [0.1, 0.0], [0.0, 0.1]]),
            np.array([[10.0, 10.0], [10.1, 10.0], [10.0, 10.1]]),
        ]
    )
    k_labels = kmeans_plus_plus(points, 2, seed=0)
    assert len(np.unique(k_labels)) == 2
    assert len(np.unique(k_labels[:3])) == 1
    assert len(np.unique(k_labels[3:])) == 1

    embeddings, truth, _ = _speakers(180, seed=5, n_speakers=4)
    labels = SpectralClusterer()(embeddings.astype(np.float32))
    assert len(np.unique(labels)) == 4
    for speaker in range(4):
        assert len(np.unique(labels[truth == speaker])) == 1


def test_spectral_clusterer_handles_tiny_inputs_below_cluster_line() -> None:
    embeddings = np.ones((5, 16), dtype=np.float32)
    labels = SpectralClusterer(cluster_line=10)(embeddings)
    np.testing.assert_array_equal(labels, np.zeros(5, dtype=int))
