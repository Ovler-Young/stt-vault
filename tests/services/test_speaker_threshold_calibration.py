import math
import random

import pytest

from stt_vault.services.speaker_service import _best_f1_threshold


def _best_f1_by_scanning_every_candidate(scores: list[tuple[float, bool]]) -> float:
    """Reference: evaluate each same-speaker score as a threshold; ties go to the stricter one."""
    positives = sum(same for _score, same in scores)
    best_f1, best = -1.0, math.nan
    for candidate in sorted({score for score, same in scores if same}):
        accepted = [same for score, same in scores if score >= candidate]
        precision = sum(accepted) / len(accepted)
        recall = sum(accepted) / positives
        f1 = 2 * precision * recall / (precision + recall)
        if f1 >= best_f1:
            best_f1, best = f1, candidate
    return best


@pytest.mark.parametrize("seed", range(40))
def test_best_f1_threshold_matches_scanning_every_candidate(seed: int) -> None:
    rng = random.Random(seed)
    pairs = rng.randint(2, 80)
    # Coarse rounding makes tied scores, including ties across same and different pairs.
    scores = [
        (round(rng.uniform(0.0, 1.0), 1 if seed % 2 else 3), rng.random() < 0.4)
        for _ in range(pairs)
    ]
    scores.append((rng.uniform(0.0, 1.0), True))
    scores.append((rng.uniform(0.0, 1.0), False))

    same_pairs = sum(same for _score, same in scores)
    assert _best_f1_threshold(scores, same_pairs) == _best_f1_by_scanning_every_candidate(scores)
