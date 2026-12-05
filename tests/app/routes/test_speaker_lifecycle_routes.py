from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stt_vault.core.app import create_app
from stt_vault.core.config import get_settings
from stt_vault.persistence import db
from stt_vault.persistence.assets.db_asset_relocation import AssetNotFoundError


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


def test_asset_speaker_and_lifecycle_routes_return_declared_response_shapes(
    route_client: tuple[TestClient, dict[str, str]],
) -> None:
    client, headers = route_client
    settings = get_settings()
    db.create_asset(
        settings.stt_db_path,
        "asset-1",
        "recording.wav",
        "audio",
        settings.media_dir / "asset-1" / "recording.wav",
    )
    db.update_diarization_metadata(
        settings.stt_db_path,
        "asset-1",
        wav_path=settings.media_dir / "asset-1" / "recording.wav",
        duration=1.0,
        diarization_stats={},
        raw_segments=[],
        merged_segments=[],
        speaker_centroids={"SPEAKER_00": [0.1, 0.2]},
    )

    saved = client.post(
        "/api/assets/asset-1/speakers/SPEAKER_00",
        headers=headers,
        json={"display_name": "Alice"},
    )
    recomputed = client.post(
        "/api/assets/asset-1/speaker-matches/recompute",
        headers=headers,
    )
    retried = client.post("/api/assets/asset-1/retry", headers=headers)
    moved = client.post(
        "/api/assets/asset-1/move",
        headers=headers,
        json={"parent_folder_id": None},
    )
    deleted = client.delete("/api/assets/asset-1", headers=headers)
    db.record_cleanup_task(
        settings.stt_db_path,
        "asset-cleanup",
        settings.media_dir / "asset-cleanup",
        settings.exports_dir / "asset-cleanup",
    )
    cleanup = client.post("/api/assets/asset-cleanup/cleanup", headers=headers)

    assert saved.status_code == 200
    assert set(saved.json()) == {
        "id",
        "display_name",
        "centroid",
        "sample_count",
        "created_at",
        "updated_at",
    }
    assert recomputed.status_code == 200
    assert recomputed.json() == {"assets": 0}
    assert retried.json() == {"status": "queued"}
    assert retried.status_code == 200
    assert set(moved.json()) == {"id", "parent_folder_id", "updated_at"}
    assert moved.status_code == 200
    assert deleted.json() == {"status": "deleted"}
    assert deleted.status_code == 200
    assert cleanup.json() == {"status": "deleted"}
    assert cleanup.status_code == 200


def test_asset_lifecycle_mutations_do_not_preflight_load_assets(
    route_client: tuple[TestClient, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = route_client
    settings = get_settings()
    for asset_id in ("asset-retry", "asset-move", "asset-delete"):
        db.create_asset(
            settings.stt_db_path,
            asset_id,
            "recording.wav",
            "audio",
            settings.media_dir / asset_id / "recording.wav",
        )

    def fail_preflight_load(db_path: Path, asset_id: str):
        raise AssertionError(f"unexpected asset preflight for {asset_id}")

    monkeypatch.setattr(db, "get_asset", fail_preflight_load)

    retried = client.post("/api/assets/asset-retry/retry", headers=headers)
    moved = client.post(
        "/api/assets/asset-move/move",
        headers=headers,
        json={"parent_folder_id": None},
    )
    deleted = client.delete("/api/assets/asset-delete", headers=headers)

    assert retried.status_code == 200
    assert retried.json() == {"status": "queued"}
    assert moved.status_code == 200
    assert moved.json()["id"] == "asset-move"
    assert deleted.status_code == 200
    assert deleted.json() == {"status": "deleted"}


def test_asset_lifecycle_mutations_report_missing_assets_and_folders(
    route_client: tuple[TestClient, dict[str, str]],
) -> None:
    client, headers = route_client
    retry = client.post("/api/assets/missing-retry/retry", headers=headers)
    move = client.post(
        "/api/assets/missing-move/move",
        headers=headers,
        json={"parent_folder_id": None},
    )
    delete = client.delete("/api/assets/missing-delete", headers=headers)
    settings = get_settings()
    db.create_asset(
        settings.stt_db_path,
        "asset-folder",
        "recording.wav",
        "audio",
        settings.media_dir / "asset-folder" / "recording.wav",
    )
    missing_folder = client.post(
        "/api/assets/asset-folder/move",
        headers=headers,
        json={"parent_folder_id": "missing-folder"},
    )

    assert retry.status_code == 404
    assert retry.json() == {"detail": "Asset not found"}
    assert move.status_code == 404
    assert move.json() == {"detail": "Asset not found"}
    assert delete.status_code == 404
    assert delete.json() == {"detail": "Asset not found"}
    assert missing_folder.status_code == 404
    assert missing_folder.json() == {"detail": "Folder not found"}


def test_asset_move_reports_a_disappearing_asset_at_mutation_time(
    route_client: tuple[TestClient, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = route_client
    settings = get_settings()
    db.create_asset(
        settings.stt_db_path,
        "asset-disappears",
        "recording.wav",
        "audio",
        settings.media_dir / "asset-disappears" / "recording.wav",
    )
    original_move_asset = db.move_asset

    def delete_then_move(db_path: Path, asset_id: str, parent_folder_id: str | None):
        db.delete_asset_with_cleanup_task(
            db_path,
            asset_id,
            settings.media_dir / asset_id,
            settings.exports_dir / asset_id,
        )
        return original_move_asset(db_path, asset_id, parent_folder_id)

    monkeypatch.setattr(db, "move_asset", delete_then_move)

    response = client.post(
        "/api/assets/asset-disappears/move",
        headers=headers,
        json={"parent_folder_id": None},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Asset not found"}


def test_asset_move_does_not_map_unrelated_key_errors_to_missing_folders(
    route_client: tuple[TestClient, dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, headers = route_client

    def fail_move(db_path: Path, asset_id: str, parent_folder_id: str | None):
        raise KeyError("unexpected persistence failure")

    monkeypatch.setattr(db, "move_asset", fail_move)

    response = client.post(
        "/api/assets/asset-unrelated-error/move",
        headers=headers,
        json={"parent_folder_id": None},
    )

    assert response.status_code == 500


def test_asset_mutation_persistence_operations_raise_typed_missing_asset_errors(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stt.sqlite3"
    db.initialize(db_path)

    with pytest.raises(AssetNotFoundError):
        db.retry_asset(db_path, "missing-retry")
    with pytest.raises(AssetNotFoundError):
        db.move_asset(db_path, "missing-move", None)
    with pytest.raises(AssetNotFoundError):
        db.delete_asset_with_cleanup_task(
            db_path,
            "missing-delete",
            tmp_path / "media",
            tmp_path / "exports",
        )


def test_user_labels_stay_pinned_and_teach_other_recordings(
    route_client: tuple[TestClient, dict[str, str]],
) -> None:
    client, headers = route_client
    settings = get_settings()
    # Alice's saved centroid comes from many recordings on another microphone.
    db.upsert_speaker(settings.stt_db_path, "alice", "Alice", [1.0, 0.0, 0.0], 100)
    db.upsert_speaker(settings.stt_db_path, "bob", "Bob", [0.0, 1.0, 0.0], 3)
    for asset_id, centroid in (("asset-1", [0.1, 1.0, 0.0]), ("asset-2", [0.12, 1.0, 0.02])):
        db.create_asset(
            settings.stt_db_path,
            asset_id,
            f"{asset_id}.wav",
            "audio",
            settings.media_dir / asset_id / f"{asset_id}.wav",
        )
        db.update_diarization_metadata(
            settings.stt_db_path,
            asset_id,
            wav_path=settings.media_dir / asset_id / f"{asset_id}.wav",
            duration=2.0,
            diarization_stats={},
            raw_segments=[],
            merged_segments=[],
            speaker_centroids={"SPEAKER_00": centroid},
        )
        db.upsert_transcript_chunk(
            settings.stt_db_path,
            asset_id,
            0,
            {"start": 0.0, "end": 2.0, "speaker": "SPEAKER_00", "text": "hello"},
            attempts=1,
        )

    # On this microphone Alice sounds closest to Bob's centroid; the user corrects asset-1.
    saved = client.post(
        "/api/assets/asset-1/speakers/SPEAKER_00",
        headers=headers,
        json={"display_name": "Alice"},
    )
    client.post("/api/speakers/recompute", headers=headers)

    first = db.list_transcript_chunks(settings.stt_db_path, "asset-1")[0]
    second = db.list_transcript_chunks(settings.stt_db_path, "asset-2")[0]
    assert saved.status_code == 200
    assert (first["speaker_name"], first["speaker_similarity"]) == ("Alice", 1.0)
    # Alice's running centroid barely moves, but her new exemplar recognizes the same voice.
    assert second["speaker_name"] == "Alice"
    assert [e["asset_id"] for e in db.list_speaker_exemplars(settings.stt_db_path)] == ["asset-1"]
