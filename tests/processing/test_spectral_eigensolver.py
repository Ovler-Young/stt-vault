import logging
import sys
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from stt_vault.processing.diarization import _create_senko_diarizer
from stt_vault.processing.diarization.spectral import (
    install_partial_eigensolver,
    partial_spectral_embeddings,
)


class SenkoLikeSpectralCluster:
    """Mirror of the parts of Senko's SpectralCluster that the patch replaces or reads."""

    def __init__(self, min_num_spks: int = 1, max_num_spks: int = 15, oracle_num=None) -> None:
        self.min_num_spks = min_num_spks
        self.max_num_spks = max_num_spks
        self.k = oracle_num
        self.full_calls = 0

    def get_spec_embs(self, L: np.ndarray, k_oracle=None):  # noqa: N803
        self.full_calls += 1
        if k_oracle is None:
            k_oracle = self.k
        lambdas, eig_vecs = np.linalg.eigh(L)
        if k_oracle is not None:
            num_of_spk = k_oracle
        else:
            lambda_gap_list = self.getEigenGaps(
                lambdas[self.min_num_spks - 1 : self.max_num_spks + 1]
            )
            num_of_spk = np.argmax(lambda_gap_list) + self.min_num_spks
        return eig_vecs[:, :num_of_spk], num_of_spk

    def getEigenGaps(self, eig_vals):  # noqa: N802
        return [float(eig_vals[i + 1]) - float(eig_vals[i]) for i in range(len(eig_vals) - 1)]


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
    cluster = SenkoLikeSpectralCluster()

    expected_emb, expected_count = cluster.get_spec_embs(laplacian.copy())
    actual_emb, actual_count = partial_spectral_embeddings(
        cluster, laplacian.copy(), full_solver=cluster.get_spec_embs
    )

    assert cluster.full_calls == 1
    assert actual_count == expected_count
    assert actual_emb.shape == expected_emb.shape

    # Senko's float32 Laplacians must not trip the degenerate-graph fallback either.
    _, float32_count = partial_spectral_embeddings(
        cluster, laplacian.astype(np.float32), full_solver=cluster.get_spec_embs
    )
    assert cluster.full_calls == 1
    assert float32_count == expected_count
    # Eigenvectors are unique only up to sign/rotation within a shared eigenspace; compare spans.
    np.testing.assert_allclose(_projector(actual_emb), _projector(expected_emb), atol=1e-6, rtol=0)


# Senko builds the Laplacian from float32 embeddings, where "zero" eigenvalues sit near 1e-7.
@pytest.mark.parametrize("dtype", [np.float64, np.float32])
def test_degenerate_graph_defers_to_senko_solver(dtype: type[np.floating]) -> None:
    # 20 isolated speakers leave more zero eigenvalues than the 15-speaker limit inspects.
    laplacian = _pruned_laplacian(400, 20, 0.05, 3).astype(dtype)
    cluster = SenkoLikeSpectralCluster()

    expected_emb, expected_count = cluster.get_spec_embs(laplacian.copy())
    actual_emb, actual_count = partial_spectral_embeddings(
        cluster, laplacian.copy(), full_solver=cluster.get_spec_embs
    )

    assert cluster.full_calls == 2
    assert actual_count == expected_count
    np.testing.assert_array_equal(actual_emb, expected_emb)


def test_partial_eigensolver_honors_oracle_count_above_speaker_limit() -> None:
    laplacian = _pruned_laplacian(200, 4, 0.6, 4)
    cluster = SenkoLikeSpectralCluster(max_num_spks=3, oracle_num=6)

    emb, count = partial_spectral_embeddings(cluster, laplacian)

    assert count == 6
    assert emb.shape == (200, 6)


def test_install_replaces_senko_spectral_solver() -> None:
    cluster = SenkoLikeSpectralCluster()
    diarizer = SimpleNamespace(spectral_cluster=SimpleNamespace(cluster=cluster))

    assert install_partial_eigensolver(diarizer)
    _, count = cluster.get_spec_embs(_pruned_laplacian(80, 3, 0.6, 5))
    assert count == 3
    assert cluster.full_calls == 0

    cluster.get_spec_embs(_pruned_laplacian(400, 20, 0.05, 3))
    assert cluster.full_calls == 1


def test_install_keeps_unrecognized_clusterer(caplog: pytest.LogCaptureFixture) -> None:
    diarizer = SimpleNamespace(spectral_cluster=SimpleNamespace(cluster=object()))

    with caplog.at_level(logging.WARNING):
        assert not install_partial_eigensolver(diarizer)
        assert not install_partial_eigensolver(object())

    assert [record.event_name for record in caplog.records] == [
        "diarization.spectral_patch_skipped",
        "diarization.spectral_patch_skipped",
    ]


def test_senko_factory_installs_partial_eigensolver(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeDiarizer:
        def __init__(self, *, device: str, warmup: bool, quiet: bool) -> None:
            self.spectral_cluster = SimpleNamespace(cluster=SenkoLikeSpectralCluster())

    senko = ModuleType("senko")
    senko.Diarizer = FakeDiarizer
    monkeypatch.setitem(sys.modules, "senko", senko)

    diarizer = _create_senko_diarizer("cuda")

    cluster = diarizer.spectral_cluster.cluster
    _, count = cluster.get_spec_embs(_pruned_laplacian(80, 3, 0.6, 5))
    assert count == 3
    assert cluster.full_calls == 0
