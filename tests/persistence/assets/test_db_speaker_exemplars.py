from pathlib import Path

from _support.db_assets import create_processing_asset

from stt_vault.persistence import db


def _asset_with_speakers(tmp_path: Path) -> Path:
    db_path = create_processing_asset(tmp_path)
    db.create_asset(db_path, "asset-2", "other.wav", "audio", tmp_path / "other.wav")
    db.upsert_speaker(db_path, "alice", "Alice", [1.0, 0.0], 1)
    db.upsert_speaker(db_path, "bob", "Bob", [0.0, 1.0], 1)
    return db_path


def test_exemplars_record_one_confirmation_per_local_speaker(tmp_path: Path) -> None:
    db_path = _asset_with_speakers(tmp_path)

    db.upsert_speaker_exemplar(db_path, "alice", "asset-1", "SPEAKER_00", [0.9, 0.1])
    db.upsert_speaker_exemplar(db_path, "bob", "asset-2", "SPEAKER_01", [0.1, 0.9])
    db.upsert_speaker_exemplar(db_path, "bob", "asset-1", "SPEAKER_00", [0.8, 0.2])

    assert db.list_speaker_exemplars(db_path, "asset-1") == [
        {
            "speaker_id": "bob",
            "asset_id": "asset-1",
            "local_speaker": "SPEAKER_00",
            "centroid": [0.8, 0.2],
        }
    ]
    assert len(db.list_speaker_exemplars(db_path)) == 2


def test_merging_speakers_keeps_the_source_exemplars(tmp_path: Path) -> None:
    db_path = _asset_with_speakers(tmp_path)
    db.upsert_speaker_exemplar(db_path, "bob", "asset-1", "SPEAKER_01", [0.1, 0.9])

    db.merge_speakers(db_path, "bob", "alice")

    assert [e["speaker_id"] for e in db.list_speaker_exemplars(db_path)] == ["alice"]


def test_deleting_a_speaker_or_asset_removes_its_exemplars(tmp_path: Path) -> None:
    db_path = _asset_with_speakers(tmp_path)
    db.upsert_speaker_exemplar(db_path, "alice", "asset-1", "SPEAKER_00", [0.9, 0.1])
    db.upsert_speaker_exemplar(db_path, "bob", "asset-2", "SPEAKER_01", [0.1, 0.9])

    db.delete_speaker(db_path, "alice")
    with db.transaction(db_path) as conn:
        conn.execute("DELETE FROM assets WHERE id = ?", ("asset-2",))

    assert db.list_speaker_exemplars(db_path) == []
