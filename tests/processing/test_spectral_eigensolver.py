import numpy as np
import pytest

from stt_vault.processing.diarization.spectral import (
    SpectralClusterer,
    partial_spectral_embeddings,
)


def _pruned_laplacian(n: int, n_speakers: int, spread: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    centers = rng.normal(size=(n_speakers, 32))
    labels = rng.integers(0, n_speakers, n)
    x = centers[labels] + spread * rng.normal(size=(n, 32))
    x /= np.linalg.norm(x, axis=1, keepdims=True)
    affinity = x @ x.T
    keep = max(6, int(0.012 * n))
    threshold = np.sort(affinity, axis=1)[:, -keep][:, None]
    affinity = np.where(affinity >= threshold, affinity, 0.0)
    affinity = 0.5 * (affinity + affinity.T)
    np.fill_diagonal(affinity, 0.0)
    return np.diag(np.abs(affinity).sum(axis=1)) - affinity


def _projector(vectors: np.ndarray) -> np.ndarray:
    return vectors @ vectors.T


@pytest.mark.parametrize(
    ("n", "n_speakers", "spread", "seed"),
    [(12, 2, 0.5, 0), (120, 3, 0.6, 1), (400, 5, 0.8, 2), (600, 8, 1.0, 3)],
)
def test_partial_eigensolver_matches_full_eigh(
    n: int, n_speakers: int, spread: float, seed: int
) -> None:
    laplacian = _pruned_laplacian(n, n_speakers, spread, seed)
    cluster = SpectralClusterer(max_num_spks=15)
    full_calls = 0

    def full_solver(matrix: np.ndarray, k_oracle: int | None):
        nonlocal full_calls
        full_calls += 1
        return cluster.get_spec_embs(matrix, k_oracle)

    expected_emb, expected_count = full_solver(laplacian.copy(), None)
    actual_emb, actual_count = partial_spectral_embeddings(
        cluster, laplacian.copy(), full_solver=full_solver
    )

    assert full_calls == 1
    assert actual_count == expected_count
    assert actual_emb.shape == expected_emb.shape

    _, float32_count = partial_spectral_embeddings(
        cluster, laplacian.astype(np.float32), full_solver=full_solver
    )
    assert full_calls == 1
    assert float32_count == expected_count
    np.testing.assert_allclose(_projector(actual_emb), _projector(expected_emb), atol=1e-6, rtol=0)


@pytest.mark.parametrize("dtype", [np.float64, np.float32])
def test_degenerate_graph_defers_to_full_solver(dtype: type[np.floating]) -> None:
    laplacian = _pruned_laplacian(400, 20, 0.05, 3).astype(dtype)
    cluster = SpectralClusterer(max_num_spks=15)
    full_calls = 0

    def full_solver(matrix: np.ndarray, k_oracle: int | None):
        nonlocal full_calls
        full_calls += 1
        return cluster.get_spec_embs(matrix, k_oracle)

    expected_emb, expected_count = full_solver(laplacian.copy(), None)
    actual_emb, actual_count = partial_spectral_embeddings(
        cluster, laplacian.copy(), full_solver=full_solver
    )

    assert full_calls == 2
    assert actual_count == expected_count
    np.testing.assert_array_equal(actual_emb, expected_emb)


def test_partial_eigensolver_honors_oracle_count_above_speaker_limit() -> None:
    laplacian = _pruned_laplacian(200, 4, 0.6, 4)
    cluster = SpectralClusterer(max_num_spks=3, oracle_num=6)

    emb, count = partial_spectral_embeddings(cluster, laplacian)

    assert count == 6
    assert emb.shape == (200, 6)
