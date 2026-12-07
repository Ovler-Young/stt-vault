"""Spectral clustering for every recording length, with a partial eigensolver."""

from __future__ import annotations

import ctypes
import functools
import math
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple, Protocol

import numpy as np


class SenkoSpectralCluster(Protocol):
    min_num_spks: int
    max_num_spks: int
    k: int | None

    def getEigenGaps(self, eig_vals: np.ndarray) -> list[float]: ...  # noqa: N802


type SpectralEmbeddings = tuple[np.ndarray, int]
type FullSolver = Callable[[np.ndarray, int | None], SpectralEmbeddings]

# Relative size below which the largest eigengap is rounding noise. That happens only when every
# inspected eigenvalue is numerically zero (more disconnected graph components than the speaker
# limit); defer to the full solver so ties follow LAPACK's deterministic ordering.
_DEGENERATE_GAP_RTOL = 1e-9
_DEGENERATE_GAP_EPS_FACTOR = 100

MAX_SPEAKERS = 30
# Similarity, pruned, symmetrized, and Laplacian N x N float32 matrices (~16.1-16.8 bytes/pair).
SPECTRAL_BYTES_PER_PAIR = 17
DEFAULT_CLUSTERING_MAX_MEMORY_MB = 512
MIN_CHUNK_EMBEDDINGS = 500


def _degenerate_gap_tolerance(laplacian: np.ndarray) -> float:
    scale = max(1.0, float(np.abs(np.diag(laplacian)).max(initial=0.0)))
    eps = float(np.finfo(np.result_type(laplacian.dtype, np.float32)).eps)
    return max(_DEGENERATE_GAP_RTOL, _DEGENERATE_GAP_EPS_FACTOR * eps) * scale


class _LapackSyevr(NamedTuple):
    ssyevr: Any
    dsyevr: Any
    c_int: type[ctypes.c_int32] | type[ctypes.c_int64]
    np_int: type[np.int32] | type[np.int64]


_SYEVR_ARGTYPES = (
    ctypes.c_char_p,
    ctypes.c_char_p,
    ctypes.c_char_p,
    *([ctypes.c_void_p] * 18),
    ctypes.c_size_t,
    ctypes.c_size_t,
    ctypes.c_size_t,
)


def _bind_syevr(
    lib: ctypes.CDLL,
    ssyevr_name: str,
    dsyevr_name: str,
    c_int: type[ctypes.c_int32] | type[ctypes.c_int64],
    np_int: type[np.int32] | type[np.int64],
) -> _LapackSyevr | None:
    ssyevr = getattr(lib, ssyevr_name, None)
    dsyevr = getattr(lib, dsyevr_name, None)
    if ssyevr is None or dsyevr is None:
        return None
    for fn in (ssyevr, dsyevr):
        fn.argtypes = _SYEVR_ARGTYPES
        fn.restype = None
    return _LapackSyevr(ssyevr=ssyevr, dsyevr=dsyevr, c_int=c_int, np_int=np_int)


@functools.lru_cache(maxsize=1)
def _load_lapack_syevr() -> _LapackSyevr | None:
    """Locate ILP64 OpenBLAS (bundled with NumPy) or LP64 system LAPACK ``syevr`` symbols."""
    np_root = Path(np.__file__).resolve().parent
    openblas_candidates: list[Path] = []
    for lib_dir, pattern in (
        (np_root.parent / "numpy.libs", "*openblas*.so*"),
        (np_root / ".dylibs", "*openblas*.dylib"),
    ):
        if lib_dir.is_dir():
            openblas_candidates.extend(sorted(lib_dir.glob(pattern)))

    for cand in openblas_candidates:
        try:
            lib = ctypes.CDLL(str(cand))
        except OSError:
            continue
        bound = _bind_syevr(lib, "scipy_ssyevr_64_", "scipy_dsyevr_64_", ctypes.c_int64, np.int64)
        if bound is not None:
            return bound

    sys_candidates = (
        ("/System/Library/Frameworks/Accelerate.framework/Accelerate",)
        if sys.platform == "darwin"
        else ("liblapack.so.3", "liblapack.so")
    )
    for name in sys_candidates:
        try:
            lib = ctypes.CDLL(name)
        except OSError:
            continue
        bound = _bind_syevr(lib, "ssyevr_", "dsyevr_", ctypes.c_int32, np.int32)
        if bound is not None:
            return bound
    return None


def _full_eigh_prefix(laplacian: np.ndarray, num_eigs: int) -> tuple[np.ndarray, np.ndarray]:
    lambdas, eig_vecs = np.linalg.eigh(laplacian)
    return lambdas[:num_eigs], eig_vecs[:, :num_eigs]


def _partial_eigh(laplacian: np.ndarray, num_eigs: int) -> tuple[np.ndarray, np.ndarray]:
    """Compute the smallest ``num_eigs`` eigenpairs via LAPACK ``syevr`` or ``np.linalg.eigh``."""
    n = laplacian.shape[0]
    if n == 0 or num_eigs <= 0:
        return np.empty(0, dtype=laplacian.dtype), np.empty((n, 0), dtype=laplacian.dtype)

    m_req = min(num_eigs, n)
    lapack = _load_lapack_syevr() if m_req < n else None
    if lapack is None:
        return _full_eigh_prefix(laplacian, m_req)

    is_f32 = laplacian.dtype == np.float32
    dtype = np.float32 if is_f32 else np.float64
    c_real = ctypes.c_float if is_f32 else ctypes.c_double
    fn = lapack.ssyevr if is_f32 else lapack.dsyevr
    c_int = lapack.c_int

    a = np.array(laplacian, dtype=dtype, order="F", copy=True)
    n_c = c_int(n)
    il, iu = c_int(1), c_int(m_req)
    vl, vu, abstol = c_real(0.0), c_real(0.0), c_real(0.0)
    m_out = c_int(0)
    w = np.empty(n, dtype=dtype)
    z = np.empty((n, m_req), dtype=dtype, order="F")
    isuppz = np.empty(2 * n, dtype=lapack.np_int)
    work_q = c_real(0.0)
    iwork_q = c_int(0)
    lwork_q = c_int(-1)
    liwork_q = c_int(-1)
    info = c_int(0)

    args_prefix = (
        b"V",
        b"I",
        b"L",
        ctypes.byref(n_c),
        a.ctypes.data_as(ctypes.c_void_p),
        ctypes.byref(n_c),
        ctypes.byref(vl),
        ctypes.byref(vu),
        ctypes.byref(il),
        ctypes.byref(iu),
        ctypes.byref(abstol),
        ctypes.byref(m_out),
        w.ctypes.data_as(ctypes.c_void_p),
        z.ctypes.data_as(ctypes.c_void_p),
        ctypes.byref(n_c),
        isuppz.ctypes.data_as(ctypes.c_void_p),
    )
    fn(
        *args_prefix,
        ctypes.byref(work_q),
        ctypes.byref(lwork_q),
        ctypes.byref(iwork_q),
        ctypes.byref(liwork_q),
        ctypes.byref(info),
        1,
        1,
        1,
    )
    lwork_val = int(math.ceil(work_q.value))
    liwork_val = int(iwork_q.value)
    if info.value != 0 or lwork_val <= 0 or liwork_val <= 0:
        return _full_eigh_prefix(laplacian, m_req)

    lwork = c_int(lwork_val)
    liwork = c_int(liwork_val)
    work = np.empty(lwork_val, dtype=dtype)
    iwork = np.empty(liwork_val, dtype=lapack.np_int)
    fn(
        *args_prefix,
        work.ctypes.data_as(ctypes.c_void_p),
        ctypes.byref(lwork),
        iwork.ctypes.data_as(ctypes.c_void_p),
        ctypes.byref(liwork),
        ctypes.byref(info),
        1,
        1,
        1,
    )
    if info.value != 0 or int(m_out.value) != m_req:
        return _full_eigh_prefix(laplacian, m_req)

    return w[:m_req], np.ascontiguousarray(z[:, :m_req])


def partial_spectral_embeddings(
    spectral_cluster: SenkoSpectralCluster,
    laplacian: np.ndarray,
    k_oracle: int | None = None,
    *,
    full_solver: FullSolver | None = None,
) -> SpectralEmbeddings:
    """Compute the smallest speaker-count eigenpairs of ``laplacian`` via LAPACK's subset driver."""
    if k_oracle is None:
        k_oracle = spectral_cluster.k

    num_eigs = max(spectral_cluster.max_num_spks + 1, k_oracle or 0)
    num_eigs = min(num_eigs, laplacian.shape[0])
    lambdas, eig_vecs = _partial_eigh(laplacian, num_eigs)

    if k_oracle is not None:
        num_of_spk = k_oracle
    else:
        lambda_gap_list = spectral_cluster.getEigenGaps(
            lambdas[spectral_cluster.min_num_spks - 1 : spectral_cluster.max_num_spks + 1]
        )
        if not lambda_gap_list:
            num_of_spk = spectral_cluster.min_num_spks
        else:
            if full_solver is not None and max(lambda_gap_list) <= _degenerate_gap_tolerance(
                laplacian
            ):
                return full_solver(laplacian, k_oracle)
            num_of_spk = int(np.argmax(lambda_gap_list)) + spectral_cluster.min_num_spks

    return eig_vecs[:, :num_of_spk], num_of_spk


def _cosine_similarity_matrix(embeddings: np.ndarray) -> np.ndarray:
    arr = np.asarray(embeddings, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True).clip(min=1e-12)
    normalized = arr / norms
    return normalized @ normalized.T


def kmeans_plus_plus(
    points: np.ndarray,
    k: int,
    *,
    n_init: int = 10,
    max_iter: int = 300,
    tol: float = 1e-4,
    seed: int = 0,
) -> np.ndarray:
    """Deterministic NumPy K-Means++ clustering for spectral embeddings."""
    x = np.asarray(points, dtype=np.float64)
    n_samples = x.shape[0]
    if n_samples == 0:
        return np.empty(0, dtype=int)
    if k <= 1:
        return np.zeros(n_samples, dtype=int)
    if k >= n_samples:
        return np.arange(n_samples, dtype=int)

    rng = np.random.default_rng(seed)
    x_norm_sq = np.sum(x * x, axis=1)
    tol_scaled = tol * float(np.mean(np.var(x, axis=0))) if x.shape[1] > 0 else tol
    best_inertia = float("inf")
    best_labels = np.zeros(n_samples, dtype=int)

    for _ in range(max(1, n_init)):
        centers = np.empty((k, x.shape[1]), dtype=np.float64)
        centers[0] = x[int(rng.integers(n_samples))]
        closest_sq = np.sum((x - centers[0]) ** 2, axis=1)

        for c in range(1, k):
            total = float(closest_sq.sum())
            if not math.isfinite(total) or total <= 0.0:
                centers[c] = x[int(rng.integers(n_samples))]
            else:
                cdf = np.cumsum(closest_sq / total)
                cdf[-1] = 1.0
                idx = min(n_samples - 1, int(np.searchsorted(cdf, rng.random(), side="right")))
                centers[c] = x[idx]
            dist_sq = np.sum((x - centers[c]) ** 2, axis=1)
            closest_sq = np.minimum(closest_sq, dist_sq)

        labels = np.zeros(n_samples, dtype=int)
        min_dists = closest_sq
        for _ in range(max_iter):
            c_norm_sq = np.sum(centers * centers, axis=1)
            dists = x_norm_sq[:, None] + c_norm_sq[None, :] - 2.0 * (x @ centers.T)
            np.maximum(dists, 0.0, out=dists)
            labels = np.argmin(dists, axis=1)
            min_dists = dists[np.arange(n_samples), labels]

            new_centers = np.empty_like(centers)
            # Empty clusters are re-seeded at the farthest points, marked used in a scratch copy
            # so ``min_dists`` keeps matching ``labels`` for the inertia that ranks restarts.
            reseed_dists: np.ndarray | None = None
            for j in range(k):
                members = labels == j
                if np.any(members):
                    new_centers[j] = x[members].mean(axis=0)
                else:
                    if reseed_dists is None:
                        reseed_dists = min_dists.copy()
                    farthest = int(np.argmax(reseed_dists))
                    new_centers[j] = x[farthest]
                    reseed_dists[farthest] = -1.0

            shift = float(np.sum((new_centers - centers) ** 2))
            centers = new_centers
            if shift <= tol_scaled:
                break

        inertia = float(np.sum(min_dists))
        if inertia < best_inertia:
            best_inertia = inertia
            best_labels = labels.copy()

    return best_labels


def _filter_minor_clusters(
    labels: np.ndarray, embeddings: np.ndarray, min_cluster_size: int
) -> np.ndarray:
    cset = np.unique(labels)
    csize = np.array([(labels == label).sum() for label in cset])
    minor_idx = np.where(csize < min_cluster_size)[0]
    if len(minor_idx) == 0:
        return labels

    major_idx = np.where(csize >= min_cluster_size)[0]
    if len(major_idx) == 0:
        return np.zeros_like(labels)

    minor_cset = set(cset[minor_idx].tolist())
    major_cset = cset[major_idx]
    major_centers = np.stack([embeddings[labels == label].mean(axis=0) for label in major_cset])
    major_centers /= np.linalg.norm(major_centers, axis=1, keepdims=True).clip(min=1e-12)

    updated = labels.copy()
    for i, label in enumerate(labels):
        if int(label) in minor_cset:
            vec = embeddings[i]
            vec_norm = float(np.linalg.norm(vec))
            sims = (vec / max(vec_norm, 1e-12)) @ major_centers.T
            updated[i] = major_cset[int(np.argmax(sims))]
    return updated


def _merge_by_cosine(labels: np.ndarray, embeddings: np.ndarray, threshold: float) -> np.ndarray:
    if not (0.0 < threshold <= 1.0):
        raise ValueError("mer_cos threshold must be in (0, 1]")
    updated = labels.copy()
    while True:
        cset = np.unique(updated)
        if len(cset) <= 1:
            return updated
        centers = np.stack([embeddings[updated == label].mean(axis=0) for label in cset])
        affinity = _cosine_similarity_matrix(centers)
        np.fill_diagonal(affinity, -np.inf)
        i, j = np.unravel_index(int(np.argmax(affinity)), affinity.shape)
        if float(affinity[i, j]) < threshold:
            return updated
        updated[updated == cset[j]] = cset[i]


class SpectralClusterer:
    """Self-contained spectral clustering with eigengap speaker counting and cosine merge."""

    def __init__(
        self,
        *,
        min_num_spks: int = 1,
        max_num_spks: int = MAX_SPEAKERS,
        pval: float = 0.012,
        min_pnum: int = 6,
        min_cluster_size: int = 4,
        mer_cos: float | None = 0.875,
        cluster_line: int = 10,
        oracle_num: int | None = None,
    ) -> None:
        self.min_num_spks = min_num_spks
        self.max_num_spks = max_num_spks
        self.pval = pval
        self.min_pnum = min_pnum
        self.min_cluster_size = min_cluster_size
        self.mer_cos = mer_cos
        self.cluster_line = cluster_line
        self.k = oracle_num
        self.cluster = self

    def __call__(self, embeddings: np.ndarray) -> np.ndarray:
        if embeddings.ndim != 2:
            raise ValueError(f"Expected 2-D embeddings array, got shape {embeddings.shape}")
        if embeddings.shape[0] < self.cluster_line:
            return np.zeros(embeddings.shape[0], dtype=int)

        sim_mat = _cosine_similarity_matrix(embeddings)
        pruned = self.p_pruning(sim_mat)
        sym = 0.5 * (pruned + pruned.T)
        laplacian = self.get_laplacian(sym)
        spec_embs, num_of_spk = partial_spectral_embeddings(
            self, laplacian, full_solver=self.get_spec_embs
        )
        labels = kmeans_plus_plus(spec_embs, num_of_spk, seed=0)
        labels = _filter_minor_clusters(labels, embeddings, self.min_cluster_size)
        if self.mer_cos is not None:
            labels = _merge_by_cosine(labels, embeddings, self.mer_cos)
        return labels

    def p_pruning(self, affinity: np.ndarray, pval: float | None = None) -> np.ndarray:
        cutoff = self.pval if pval is None else pval
        n_rows = affinity.shape[0]
        n_elems = min(int((1.0 - cutoff) * n_rows), n_rows - self.min_pnum)
        if n_elems <= 0:
            return affinity
        for i in range(n_rows):
            low_indices = np.argpartition(affinity[i], n_elems - 1)[:n_elems]
            affinity[i, low_indices] = 0.0
        return affinity

    def get_laplacian(self, affinity: np.ndarray) -> np.ndarray:
        np.fill_diagonal(affinity, 0.0)
        degree = np.sum(np.abs(affinity), axis=1)
        return np.diag(degree) - affinity

    def get_spec_embs(
        self, laplacian: np.ndarray, k_oracle: int | None = None
    ) -> SpectralEmbeddings:
        if k_oracle is None:
            k_oracle = self.k
        lambdas, eig_vecs = np.linalg.eigh(laplacian)
        if k_oracle is not None:
            num_of_spk = k_oracle
        else:
            gaps = self.getEigenGaps(lambdas[self.min_num_spks - 1 : self.max_num_spks + 1])
            num_of_spk = int(np.argmax(gaps)) + self.min_num_spks if gaps else self.min_num_spks
        return eig_vecs[:, :num_of_spk], num_of_spk

    def getEigenGaps(self, eig_vals: np.ndarray) -> list[float]:  # noqa: N802
        return [float(eig_vals[i + 1]) - float(eig_vals[i]) for i in range(len(eig_vals) - 1)]


def max_embeddings_for_memory(max_memory_mb: float) -> int:
    budget = max_memory_mb * 1024 * 1024
    return max(MIN_CHUNK_EMBEDDINGS, math.isqrt(int(budget // SPECTRAL_BYTES_PER_PAIR)))


class ChunkedSpectralClustering:
    """Clusterer wrapper that bounds spectral memory via consecutive chunks and centroid merging."""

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


def create_spectral_clustering(
    *,
    max_speakers: int = MAX_SPEAKERS,
    max_memory_mb: float = DEFAULT_CLUSTERING_MAX_MEMORY_MB,
    mer_cos: float = 0.875,
) -> ChunkedSpectralClustering:
    """Construct memory-bounded spectral clustering with Senko-compatible parameters."""
    base = SpectralClusterer(max_num_spks=max_speakers, mer_cos=mer_cos)
    return ChunkedSpectralClustering(base, max_points=max_embeddings_for_memory(max_memory_mb))


__all__ = [
    "ChunkedSpectralClustering",
    "DEFAULT_CLUSTERING_MAX_MEMORY_MB",
    "MAX_SPEAKERS",
    "MIN_CHUNK_EMBEDDINGS",
    "SPECTRAL_BYTES_PER_PAIR",
    "SenkoSpectralCluster",
    "SpectralClusterer",
    "create_spectral_clustering",
    "kmeans_plus_plus",
    "max_embeddings_for_memory",
    "partial_spectral_embeddings",
]
