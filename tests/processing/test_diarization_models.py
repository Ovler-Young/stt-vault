import hashlib
from pathlib import Path

import pytest

from stt_vault.processing.diarization.models import (
    CAMPPLUS_MODEL,
    SILERO_VAD_MODEL,
    ModelSpec,
    default_cache_dir,
    ensure_models,
    resolve_model_path,
)


def _spec(name: str, payload: bytes) -> ModelSpec:
    return ModelSpec(
        name=name,
        filename=f"{name}.onnx",
        url=f"https://example.invalid/{name}.onnx",
        sha256=hashlib.sha256(payload).hexdigest(),
    )


def test_resolve_model_path_prefers_explicit_dir_then_baked_then_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = b"valid-onnx-bytes"
    spec = _spec("demo", payload)

    explicit_dir = tmp_path / "explicit"
    baked_dir = tmp_path / "baked"
    cache_home = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_home))

    with pytest.raises(FileNotFoundError):
        resolve_model_path(spec, models_dir=explicit_dir, baked_models_dir=baked_dir)

    explicit_dir.mkdir()
    (explicit_dir / spec.filename).write_bytes(payload)
    assert resolve_model_path(spec, models_dir=explicit_dir) == explicit_dir / spec.filename

    baked_dir.mkdir()
    (baked_dir / spec.filename).write_bytes(payload)
    assert resolve_model_path(spec, baked_models_dir=baked_dir) == baked_dir / spec.filename

    # Absent from baked_dir -> falls back to XDG cache via atomic download.
    downloads: list[str] = []

    def downloader(url: str, dst: Path) -> None:
        downloads.append(url)
        dst.write_bytes(payload)

    resolved = resolve_model_path(
        spec,
        baked_models_dir=tmp_path / "missing-baked",
        downloader=downloader,
    )
    assert downloads == [spec.url]
    assert resolved == default_cache_dir() / spec.filename
    assert resolved.read_bytes() == payload

    # Second call uses cached artifact without re-downloading.
    assert (
        resolve_model_path(
            spec,
            baked_models_dir=tmp_path / "missing-baked",
            downloader=lambda *_args: (_ for _ in ()).throw(AssertionError("should be cached")),
        )
        == resolved
    )


def test_resolve_model_path_rejects_corrupt_checksum_and_cleans_temp_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = _spec("corrupt", b"expected")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    with pytest.raises(RuntimeError, match="Checksum mismatch"):
        resolve_model_path(
            spec,
            baked_models_dir=tmp_path / "missing",
            downloader=lambda _url, dst: dst.write_bytes(b"tampered"),
        )

    cache_dir = default_cache_dir()
    assert not (cache_dir / spec.filename).exists()
    assert list(cache_dir.glob("*.tmp")) == []


def test_ensure_models_populates_and_verifies_target_dir(tmp_path: Path) -> None:
    calls: list[str] = []
    fake_bytes = {
        SILERO_VAD_MODEL.url: b"silero",
        CAMPPLUS_MODEL.url: b"campplus",
    }
    patched_specs = (
        _spec("silero_vad_sequence", fake_bytes[SILERO_VAD_MODEL.url]),
        _spec("campplus_zh_en", fake_bytes[CAMPPLUS_MODEL.url]),
    )
    # Verify real ensure_models fails checksum when given non-matching bytes and cleans up.
    with pytest.raises(RuntimeError, match="Checksum mismatch"):
        ensure_models(tmp_path, downloader=lambda url, dst: dst.write_bytes(fake_bytes[url]))
    assert list(tmp_path.glob("*.tmp")) == []

    # Check real resolve_model_path succeeds against matching files in explicit directory.
    for spec, payload in zip(patched_specs, fake_bytes.values(), strict=True):
        (tmp_path / spec.filename).write_bytes(payload)
        assert resolve_model_path(spec, models_dir=tmp_path) == tmp_path / spec.filename
        calls.append(spec.name)
    assert calls == ["silero_vad_sequence", "campplus_zh_en"]
