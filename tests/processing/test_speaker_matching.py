import numpy as np

from stt_vault.core.models.records import KnownSpeaker, SpeakerExemplar
from stt_vault.processing.diarization import (
    _linear_sum_assignment_max,
    confirmed_local_speakers,
    match_speakers,
)


def known(speaker_id: str, name: str, centroid: list[float]) -> KnownSpeaker:
    return {
        "id": speaker_id,
        "display_name": name,
        "centroid": centroid,
        "sample_count": 1,
        "created_at": 0,
        "updated_at": 0,
    }


def exemplar(speaker_id: str, asset_id: str, local: str, centroid: list[float]) -> SpeakerExemplar:
    return {
        "speaker_id": speaker_id,
        "asset_id": asset_id,
        "local_speaker": local,
        "centroid": centroid,
    }


ALICE = known("alice", "Alice", [1.0, 0.0, 0.0])
BOB = known("bob", "Bob", [0.0, 1.0, 0.0])


def test_two_local_speakers_cannot_both_become_the_same_known_speaker() -> None:
    matches = match_speakers(
        {"SPEAKER_00": [1.0, 0.05, 0.0], "SPEAKER_01": [1.0, 0.2, 0.0]},
        [ALICE, BOB],
        0.9,
    )

    assert matches["SPEAKER_00"]["speaker_id"] == "alice"
    assert matches["SPEAKER_01"] == {
        "speaker_id": "SPEAKER_01",
        "display_name": "SPEAKER_01",
        "score": None,
    }


def test_assignment_prefers_matching_more_speakers_over_one_best_score() -> None:
    carol = known("carol", "Carol", [0.8686, 0.4955, 0.0])
    matches = match_speakers(
        # SPEAKER_00 is closest to Alice (0.98) but also clears Carol (0.95); SPEAKER_01 only
        # clears Alice (0.93). Giving SPEAKER_00 its single best match would leave one unmatched.
        {"SPEAKER_00": [0.9799, 0.1994, 0.0], "SPEAKER_01": [0.9298, -0.3681, 0.0]},
        [ALICE, carol],
        0.9,
    )

    assert matches["SPEAKER_00"]["speaker_id"] == "carol"
    assert matches["SPEAKER_01"]["speaker_id"] == "alice"


def test_confirmed_exemplar_recognizes_a_voice_far_from_the_running_centroid() -> None:
    headset_voice = [0.0, 0.0, 1.0]
    matches = match_speakers(
        {"SPEAKER_00": [0.05, 0.0, 1.0]},
        [ALICE, BOB],
        0.9,
        exemplars=[exemplar("alice", "asset-old", "SPEAKER_03", headset_voice)],
    )

    assert matches["SPEAKER_00"]["speaker_id"] == "alice"
    assert matches["SPEAKER_00"]["score"] is not None
    assert matches["SPEAKER_00"]["score"] > 0.99


def test_confirmed_local_speakers_stay_pinned_and_leave_the_pool() -> None:
    matches = match_speakers(
        {"SPEAKER_00": [0.0, 1.0, 0.0], "SPEAKER_01": [1.0, 0.0, 0.0]},
        [ALICE, BOB],
        0.9,
        confirmed={"SPEAKER_00": "alice"},
    )

    assert matches["SPEAKER_00"] == {"speaker_id": "alice", "display_name": "Alice", "score": 1.0}
    assert matches["SPEAKER_01"]["speaker_id"] == "SPEAKER_01"


def test_confirmations_require_the_same_asset_and_unchanged_centroid() -> None:
    exemplars = [
        exemplar("alice", "asset-1", "SPEAKER_00", [1.0, 0.0, 0.0]),
        exemplar("bob", "asset-1", "SPEAKER_01", [0.0, 1.0, 0.0]),
        exemplar("bob", "asset-2", "SPEAKER_02", [0.0, 0.0, 1.0]),
    ]
    centroids = {
        "SPEAKER_00": [1.0, 0.0, 0.0],
        "SPEAKER_01": [0.5, 0.5, 0.0],  # re-diarized: label now refers to a different voice
        "SPEAKER_02": [0.0, 0.0, 1.0],
    }

    assert confirmed_local_speakers("asset-1", centroids, exemplars) == {"SPEAKER_00": "alice"}


def test_references_with_other_dimensions_are_ignored() -> None:
    matches = match_speakers(
        {"SPEAKER_00": [1.0, 0.0, 0.0]},
        [known("legacy", "Legacy", [1.0, 0.0])],
        0.5,
    )

    assert matches["SPEAKER_00"]["speaker_id"] == "SPEAKER_00"


def test_linear_sum_assignment_max_handles_square_rectangular_empty_and_ties() -> None:
    assert _linear_sum_assignment_max(np.empty((0, 3), dtype=np.float64)) == ([], [])
    assert _linear_sum_assignment_max(np.empty((3, 0), dtype=np.float64)) == ([], [])

    # Square matrix
    square = np.array([[4.0, 1.0, 3.0], [2.0, 0.0, 5.0], [3.0, 2.0, 2.0]])
    rows, cols = _linear_sum_assignment_max(square)
    assert rows == [0, 1, 2]
    assert len(set(cols)) == 3
    assert square[rows, cols].sum() == 11.0  # 3 + 5 + 3 or 4 + 5 + 2

    # Tall matrix (m > n): exercises internal transpose
    tall = np.array([[10.0, 1.0], [1.0, 10.0], [2.0, 2.0], [3.0, 3.0]])
    t_rows, t_cols = _linear_sum_assignment_max(tall)
    assert (t_rows, t_cols) == ([0, 1], [0, 1])

    # Wide matrix (m < n)
    wide = np.array([[1.0, 9.0, 2.0, 0.0], [0.0, 2.0, 8.0, 1.0]])
    w_rows, w_cols = _linear_sum_assignment_max(wide)
    assert (w_rows, w_cols) == ([0, 1], [1, 2])

    # Tie matrix: exact maximum weight even when all entries tie
    ties = np.ones((3, 3), dtype=np.float64)
    tie_rows, tie_cols = _linear_sum_assignment_max(ties)
    assert tie_rows == [0, 1, 2]
    assert len(set(tie_cols)) == 3
    assert ties[tie_rows, tie_cols].sum() == 3.0
