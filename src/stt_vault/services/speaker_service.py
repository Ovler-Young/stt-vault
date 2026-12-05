import math
from uuid import uuid4

from fastapi import HTTPException

from stt_vault.core.config import Settings
from stt_vault.core.models.records import AssetRecord
from stt_vault.persistence.assets.db_asset_records import get_asset
from stt_vault.persistence.assets.db_speaker_assignments import relabel_asset_speakers
from stt_vault.persistence.assets.db_speakers import (
    find_speaker_by_display_name,
    list_speaker_exemplars,
    list_speakers,
)
from stt_vault.processing.diarization import (
    confirmed_local_speakers,
    cosine_similarity,
    match_speakers,
)


def clean_display_name(display_name: str) -> str:
    value = display_name.strip()
    if not value:
        raise HTTPException(status_code=400, detail="Display name is required")
    if len(value) > 120:
        raise HTTPException(status_code=400, detail="Display name is too long")
    return value


def resolve_speaker_id(
    settings: Settings,
    asset: AssetRecord,
    local_speaker: str,
    display_name: str,
) -> str:
    for segment in asset.get("transcript_segments") or []:
        if segment.get("speaker") != local_speaker:
            continue
        speaker_id = segment.get("speaker_id")
        if speaker_id and speaker_id != local_speaker:
            return speaker_id

    existing = find_speaker_by_display_name(settings.stt_db_path, display_name)
    if existing is not None:
        return existing["id"]

    return f"spk_{uuid4().hex[:12]}"


def count_local_speaker_segments(asset: AssetRecord, local_speaker: str) -> int:
    return max(
        1,
        sum(
            1
            for segment in asset.get("transcript_segments") or []
            if segment["speaker"] == local_speaker
        ),
    )


def recompute_asset_speaker_matches(settings: Settings, asset_ids: list[str]) -> list[str]:
    updated_asset_ids = []
    known_speakers = list_speakers(settings.stt_db_path)
    exemplars = list_speaker_exemplars(settings.stt_db_path)
    for asset_id in dict.fromkeys(asset_ids):
        asset = get_asset(settings.stt_db_path, asset_id, include_event_history=False)
        if asset is None:
            continue

        centroids = asset.get("speaker_centroids") or {}
        transcript_segments = asset.get("transcript_segments") or []
        if not centroids or not transcript_segments:
            continue

        matches = match_speakers(
            centroids,
            known_speakers,
            settings.speaker_similarity_threshold,
            exemplars=exemplars,
            confirmed=confirmed_local_speakers(asset_id, centroids, exemplars),
        )
        relabel_asset_speakers(settings.stt_db_path, asset_id, matches)
        updated_asset_ids.append(asset_id)
    return updated_asset_ids


def _precision_recall(
    scores: list[tuple[float, bool]], threshold: float
) -> tuple[float | None, float | None]:
    predicted = [same for score, same in scores if score >= threshold]
    positives = sum(same for _score, same in scores)
    true_positives = sum(predicted)
    precision = true_positives / len(predicted) if predicted else None
    recall = true_positives / positives if positives else None
    return precision, recall


def _best_f1_threshold(scores: list[tuple[float, bool]], same_pairs: int) -> float:
    """Return the same-speaker score whose threshold has the best F1, preferring the stricter one.

    One pass over the scores from highest to lowest: at each distinct score, everything seen so far
    is what that threshold accepts.
    """
    ordered = sorted(scores, key=lambda item: item[0], reverse=True)
    best_f1 = -1.0
    best_threshold = ordered[0][0]
    accepted = true_positives = 0
    index = 0
    while index < len(ordered):
        threshold = ordered[index][0]
        has_same_pair = False
        while index < len(ordered) and ordered[index][0] == threshold:
            accepted += 1
            true_positives += ordered[index][1]
            has_same_pair = has_same_pair or ordered[index][1]
            index += 1
        if not has_same_pair:
            continue
        precision = true_positives / accepted
        recall = true_positives / same_pairs
        f1 = 2 * precision * recall / (precision + recall)
        if f1 > best_f1:
            best_f1, best_threshold = f1, threshold
    return best_threshold


def calibrate_speaker_threshold(settings: Settings) -> dict[str, float | int | None]:
    """Score every pair of confirmed exemplars from different recordings.

    Pairs confirmed as the same speaker should clear the threshold and other pairs should not.
    The suggestion is the threshold with the best F1 (ties go to the stricter threshold); it stays
    ``None`` until there are confirmed pairs of both kinds.
    """
    exemplars = list_speaker_exemplars(settings.stt_db_path)
    scores = [
        (
            cosine_similarity(left["centroid"], right["centroid"]),
            left["speaker_id"] == right["speaker_id"],
        )
        for index, left in enumerate(exemplars)
        for right in exemplars[index + 1 :]
        if left["asset_id"] != right["asset_id"] and len(left["centroid"]) == len(right["centroid"])
    ]
    same_pairs = sum(same for _score, same in scores)
    different_pairs = len(scores) - same_pairs

    suggested: float | None = None
    if same_pairs and different_pairs:
        candidate = _best_f1_threshold(scores, same_pairs)
        # Round down so the boundary pair still clears the reported threshold.
        suggested = math.floor(candidate * 10_000) / 10_000

    current_precision, current_recall = _precision_recall(
        scores, settings.speaker_similarity_threshold
    )
    suggested_precision, suggested_recall = (
        _precision_recall(scores, suggested) if suggested is not None else (None, None)
    )
    return {
        "confirmed_exemplars": len(exemplars),
        "same_speaker_pairs": same_pairs,
        "different_speaker_pairs": different_pairs,
        "current_threshold": settings.speaker_similarity_threshold,
        "current_precision": current_precision,
        "current_recall": current_recall,
        "suggested_threshold": suggested,
        "suggested_precision": suggested_precision,
        "suggested_recall": suggested_recall,
    }


__all__ = [
    "calibrate_speaker_threshold",
    "clean_display_name",
    "count_local_speaker_segments",
    "recompute_asset_speaker_matches",
    "resolve_speaker_id",
]
