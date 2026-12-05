"""Spectral clustering for every recording length, with a partial eigensolver.

Senko switches recordings of 20 minutes or longer to UMAP+HDBSCAN, which drops speakers with less
than ~20 s of speech and is not reproducible run to run. STT Vault instead uses Senko's spectral
clusterer everywhere, with a 30-speaker search window and chunking to stay within a memory budget.

Senko's ``SpectralCluster.get_spec_embs`` runs ``np.linalg.eigh`` on the full N x N Laplacian,
but only the smallest ``max_num_spks + 1`` eigenpairs are ever read: the eigengap search looks at
those eigenvalues and the clustering embedding keeps at most ``max_num_spks`` eigenvectors.
LAPACK's subset driver returns exactly those eigenpairs, so for any graph that is not degenerate
the speaker count and labels stay the same while the step that dominates clustering time for long
recordings gets several times faster.
A degenerate graph whose speaker count is decided by rounding noise is handed back to Senko.
"""

import logging
import math
from collections.abc import Callable
from typing import Protocol

import numpy as np
from scipy.linalg import eigh

logger = logging.getLogger(__name__)


class SenkoSpectralCluster(Protocol):
    min_num_spks: int
    max_num_spks: int
    k: int | None

    def getEigenGaps(self, eig_vals: np.ndarray) -> list[float]: ...  # noqa: N802


type SpectralEmbeddings = tuple[np.ndarray, int]
type FullSolver = Callable[[np.ndarray, int | None], SpectralEmbeddings]

# Relative size below which the largest eigengap is rounding noise. That happens only when every
# inspected eigenvalue is numerically zero (more disconnected graph components than the speaker
# limit); Senko's pick is then decided by LAPACK rounding, so defer to its own solver to keep it.
# Senko's Laplacian is float32, whose "zero" eigenvalues sit near 1e-7, so the floor scales with
# the precision the solver runs in.
_DEGENERATE_GAP_RTOL = 1e-9
_DEGENERATE_GAP_EPS_FACTOR = 100


def _degenerate_gap_tolerance(laplacian: np.ndarray) -> float:
    scale = max(1.0, float(np.abs(np.diag(laplacian)).max(initial=0.0)))
    eps = float(np.finfo(np.result_type(laplacian.dtype, np.float32)).eps)
    return max(_DEGENERATE_GAP_RTOL, _DEGENERATE_GAP_EPS_FACTOR * eps) * scale


def partial_spectral_embeddings(
    spectral_cluster: SenkoSpectralCluster,
    laplacian: np.ndarray,
    k_oracle: int | None = None,
    *,
    full_solver: FullSolver | None = None,
) -> SpectralEmbeddings:
    """Drop-in replacement for ``SpectralCluster.get_spec_embs`` that skips unused eigenpairs."""
    if k_oracle is None:
        k_oracle = spectral_cluster.k

    num_eigs = max(spectral_cluster.max_num_spks + 1, k_oracle or 0)
    num_eigs = min(num_eigs, laplacian.shape[0])
    lambdas, eig_vecs = eigh(
        laplacian,
        subset_by_index=[0, num_eigs - 1],
        driver="evr",
        check_finite=False,
    )

    if k_oracle is not None:
        num_of_spk = k_oracle
    else:
        lambda_gap_list = spectral_cluster.getEigenGaps(
            lambdas[spectral_cluster.min_num_spks - 1 : spectral_cluster.max_num_spks + 1]
        )
        if full_solver is not None and max(lambda_gap_list, default=0.0) <= (
            _degenerate_gap_tolerance(laplacian)
        ):
            return full_solver(laplacian, k_oracle)
        num_of_spk = int(np.argmax(lambda_gap_list)) + spectral_cluster.min_num_spks

    return eig_vecs[:, :num_of_spk], num_of_spk


_REQUIRED_ATTRIBUTES = ("get_spec_embs", "getEigenGaps", "min_num_spks", "max_num_spks", "k")


def install_partial_eigensolver(diarizer: object) -> bool:
    """Patch a Senko diarizer's spectral clusterer in place; keep Senko's solver if it changed."""
    common_clustering = getattr(diarizer, "spectral_cluster", None)
    spectral_cluster = getattr(common_clustering, "cluster", None)
    if spectral_cluster is None or not all(
        hasattr(spectral_cluster, name) for name in _REQUIRED_ATTRIBUTES
    ):
        logger.warning(
            "Senko spectral clusterer not recognized; keeping its full eigensolver",
            extra={"event_name": "diarization.spectral_patch_skipped"},
        )
        return False

    full_solver: FullSolver = spectral_cluster.get_spec_embs

    def get_spec_embs(laplacian: np.ndarray, k_oracle: int | None = None) -> SpectralEmbeddings:
        return partial_spectral_embeddings(
            spectral_cluster, laplacian, k_oracle, full_solver=full_solver
        )

    spectral_cluster.get_spec_embs = get_spec_embs
    return True


# Senko's default of 15 makes the eigengap search collapse (to as few as one speaker) once a
# recording has more speakers than that; 30 keeps large meetings countable at negligible cost.
MAX_SPEAKERS = 30
# Peak memory of Senko's spectral step, measured with tracemalloc from N = 500 to 4000: the
# similarity, pruned, symmetrized and Laplacian N x N float32 matrices come to ~16.1-16.8 bytes
# per embedding pair. Rounded up for LAPACK workspace.
SPECTRAL_BYTES_PER_PAIR = 17
DEFAULT_CLUSTERING_MAX_MEMORY_MB = 512
# Below this a chunk holds only minutes of speech, and per-chunk speaker clusters get too small
# for the cross-chunk merge to rejoin reliably.
MIN_CHUNK_EMBEDDINGS = 500


def max_embeddings_for_memory(max_memory_mb: float) -> int:
    budget = max_memory_mb * 1024 * 1024
    return max(MIN_CHUNK_EMBEDDINGS, math.isqrt(int(budget // SPECTRAL_BYTES_PER_PAIR)))


class ChunkedSpectralClustering:
    """Senko ``CommonClustering`` wrapper that keeps the spectral problem within a memory budget.

    Recordings with more embeddings than fit are split into consecutive chunks of at most
    ``max_points`` windows. Each chunk is clustered on its own; the chunk-level speaker clusters
    are then merged across chunks, most similar pair first, while their centroids' cosine
    similarity reaches Senko's own same-speaker merge threshold (``mer_cos``). Every window keeps
    the label of its chunk cluster, so nothing is sampled away.
    """

    def __init__(self, clustering: Callable[[np.ndarray], np.ndarray], *, max_points: int) -> None:
        self.clustering = clustering
        self.cluster = getattr(clustering, "cluster", None)
        self.max_points = max_points
        self.merge_threshold = getattr(clustering, "mer_cos", None) or 0.875

    def __call__(self, embeddings: np.ndarray) -> np.ndarray:
        count = embeddings.shape[0]
        if count <= self.max_points:
            return self.clustering(embeddings)

        labels = np.empty(count, dtype=int)
        sums: list[np.ndarray] = []
        for indices in np.array_split(np.arange(count), math.ceil(count / self.max_points)):
            chunk_labels = np.asarray(self.clustering(embeddings[indices]))
            for label in np.unique(chunk_labels):
                members = indices[chunk_labels == label]
                labels[members] = len(sums)
                sums.append(embeddings[members].sum(axis=0, dtype=np.float64))
        return _merge_clusters(np.stack(sums), self.merge_threshold)[labels]


def _merge_clusters(sums: np.ndarray, threshold: float) -> np.ndarray:
    """Agglomerate clusters (given as embedding sums) while centroid cosine >= threshold."""
    group = np.arange(len(sums))
    while True:
        ids = np.unique(group)
        if len(ids) == 1:
            return group
        centroids = np.stack([sums[group == g].sum(axis=0) for g in ids])
        centroids /= np.linalg.norm(centroids, axis=1, keepdims=True).clip(min=1e-12)
        similarity = centroids @ centroids.T
        np.fill_diagonal(similarity, -np.inf)
        left, right = np.unravel_index(np.argmax(similarity), similarity.shape)
        if similarity[left, right] < threshold:
            return group
        group[group == ids[right]] = ids[left]


def use_spectral_for_all_lengths(
    diarizer: object,
    *,
    max_speakers: int = MAX_SPEAKERS,
    max_memory_mb: float = DEFAULT_CLUSTERING_MAX_MEMORY_MB,
) -> bool:
    """Route Senko's long-recording UMAP+HDBSCAN path to memory-bounded spectral clustering."""
    common_clustering = getattr(diarizer, "spectral_cluster", None)
    spectral_cluster = getattr(common_clustering, "cluster", None)
    if (
        common_clustering is None
        or not hasattr(spectral_cluster, "max_num_spks")
        or not hasattr(diarizer, "umap_hdbscan_cluster")
    ):
        logger.warning(
            "Senko clusterers not recognized; keeping its clustering selection",
            extra={"event_name": "diarization.spectral_routing_skipped"},
        )
        return False

    spectral_cluster.max_num_spks = max_speakers
    chunked = ChunkedSpectralClustering(
        common_clustering, max_points=max_embeddings_for_memory(max_memory_mb)
    )
    diarizer.spectral_cluster = chunked
    diarizer.umap_hdbscan_cluster = chunked
    return True


__all__ = [
    "DEFAULT_CLUSTERING_MAX_MEMORY_MB",
    "MAX_SPEAKERS",
    "ChunkedSpectralClustering",
    "max_embeddings_for_memory",
    "install_partial_eigensolver",
    "partial_spectral_embeddings",
    "use_spectral_for_all_lengths",
]
