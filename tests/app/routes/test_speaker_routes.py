from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stt_vault.core.app import create_app
from stt_vault.core.config import get_settings
from stt_vault.persistence import db


@pytest.fixture
def route_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[tuple[TestClient, dict[str, str]]]:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("STT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("STT_DB_PATH", str(data_dir / "app.sqlite3"))
    monkeypatch.setenv("ADMIN_PASSWORD", "secret")
    monkeypatch.setenv("JWT_SECRET", "test-jwt-secret-that-is-long-enough-for-hs256-signing")
    get_settings.cache_clear()
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        token_response = client.post("/api/auth/token", json={"password": "secret"})
        assert token_response.status_code == 200
        yield client, {"Authorization": f"Bearer {token_response.json()['access_token']}"}
    get_settings.cache_clear()


def test_speaker_routes_return_declared_response_shapes(
    route_client: tuple[TestClient, dict[str, str]],
) -> None:
    client, headers = route_client
    settings = get_settings()
    db.upsert_speaker(settings.stt_db_path, "speaker-a", "Alice", [0.1, 0.2], 2)
    db.upsert_speaker(settings.stt_db_path, "speaker-b", "Bob", [0.3, 0.4], 1)

    listed = client.get("/api/speakers", headers=headers)
    expected_listed = [
        db.get_speaker(settings.stt_db_path, "speaker-a"),
        db.get_speaker(settings.stt_db_path, "speaker-b"),
    ]
    renamed = client.put(
        "/api/speakers/speaker-a",
        headers=headers,
        json={"display_name": "Alicia"},
    )
    renamed_speaker = db.get_speaker(settings.stt_db_path, "speaker-a")
    merged = client.post(
        "/api/speakers/speaker-a/merge",
        headers=headers,
        json={"source_speaker_id": "speaker-b"},
    )
    recomputed = client.post("/api/speakers/recompute", headers=headers)
    deleted = client.delete("/api/speakers/speaker-a", headers=headers)

    assert listed.status_code == 200
    assert all(speaker is not None for speaker in expected_listed)
    assert listed.json() == expected_listed
    assert renamed.status_code == 200
    assert renamed_speaker is not None
    assert renamed.json() == renamed_speaker
    assert merged.status_code == 200
    assert merged.json()["id"] == "speaker-a"
    assert recomputed.json() == {"assets": 0}
    assert recomputed.status_code == 200
    assert deleted.json() == {"status": "deleted"}
    assert deleted.status_code == 200


def test_speaker_and_lifecycle_routes_reject_missing_rows(
    route_client: tuple[TestClient, dict[str, str]],
) -> None:
    client, headers = route_client

    speaker = client.put(
        "/api/speakers/missing",
        headers=headers,
        json={"display_name": "Alice"},
    )
    asset = client.post(
        "/api/assets/missing/move",
        headers=headers,
        json={"parent_folder_id": None},
    )
    cleanup = client.post("/api/assets/missing/cleanup", headers=headers)

    assert speaker.status_code == 404
    assert speaker.json() == {"detail": "Speaker not found"}
    assert asset.status_code == 404
    assert asset.json() == {"detail": "Asset not found"}
    assert cleanup.status_code == 404
    assert cleanup.json() == {"detail": "Cleanup task not found"}


def test_speaker_rename_rejects_a_missing_post_mutation_row(
    route_client: tuple[TestClient, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = route_client
    settings = get_settings()
    db.upsert_speaker(settings.stt_db_path, "speaker-a", "Alice", [0.1, 0.2], 1)
    original_get_speaker = db.get_speaker
    calls = 0

    def get_speaker_then_lose_row(db_path: Path, speaker_id: str):
        nonlocal calls
        calls += 1
        return original_get_speaker(db_path, speaker_id) if calls == 1 else None

    monkeypatch.setattr(db, "get_speaker", get_speaker_then_lose_row)

    response = client.put(
        "/api/speakers/speaker-a",
        headers=headers,
        json={"display_name": "Alicia"},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Speaker not found"}


def test_threshold_calibration_scores_confirmed_voices_across_recordings(
    route_client: tuple[TestClient, dict[str, str]],
) -> None:
    client, headers = route_client
    settings = get_settings()

    empty = client.get("/api/speakers/threshold-calibration", headers=headers)

    db.upsert_speaker(settings.stt_db_path, "alice", "Alice", [1.0, 0.0], 1)
    db.upsert_speaker(settings.stt_db_path, "bob", "Bob", [0.0, 1.0], 1)
    for asset_id in ("asset-1", "asset-2", "asset-3"):
        db.create_asset(settings.stt_db_path, asset_id, "a.wav", "audio", settings.media_dir)
    db.upsert_speaker_exemplar(settings.stt_db_path, "alice", "asset-1", "SPEAKER_00", [1.0, 0.1])
    db.upsert_speaker_exemplar(settings.stt_db_path, "alice", "asset-2", "SPEAKER_01", [1.0, 0.3])
    db.upsert_speaker_exemplar(settings.stt_db_path, "bob", "asset-3", "SPEAKER_00", [0.6, 1.0])
    db.upsert_speaker_exemplar(settings.stt_db_path, "bob", "asset-1", "SPEAKER_01", [0.5, 1.0])

    calibrated = client.get("/api/speakers/threshold-calibration", headers=headers)

    assert empty.status_code == 200
    assert empty.json()["confirmed_exemplars"] == 0
    assert empty.json()["suggested_threshold"] is None
    body = calibrated.json()
    assert calibrated.status_code == 200
    assert (body["same_speaker_pairs"], body["different_speaker_pairs"]) == (2, 3)
    assert body["current_threshold"] == settings.speaker_similarity_threshold
    assert body["suggested_precision"] == 1.0
    assert body["suggested_recall"] == 1.0
    assert 0.78 < body["suggested_threshold"] <= 0.99
