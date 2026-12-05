"""Group consecutive transcript segments from the same speaker into speaker turns."""

import re

from stt_vault.core.models.records import TranscriptSegment

_CJK = re.compile(r"[　-〿㐀-鿿＀-￯]")


def speaker_label(segment: TranscriptSegment) -> str:
    return segment.get("speaker_name") or segment["speaker"]


def group_speaker_turns(segments: list[TranscriptSegment]) -> list[list[TranscriptSegment]]:
    """Split segments into runs of the same displayed speaker, skipping blank text."""
    turns: list[list[TranscriptSegment]] = []
    for segment in segments:
        if not segment["text"].strip():
            continue
        if turns and speaker_label(turns[-1][0]) == speaker_label(segment):
            turns[-1].append(segment)
        else:
            turns.append([segment])
    return turns


def merge_speaker_turns(segments: list[TranscriptSegment]) -> list[TranscriptSegment]:
    """Return one segment per speaker turn, spanning its first start to its last end."""
    merged: list[TranscriptSegment] = []
    for turn in group_speaker_turns(segments):
        first, last = turn[0], turn[-1]
        segment: TranscriptSegment = {
            **first,
            "end": last["end"],
            "text": join_text([item["text"] for item in turn]),
        }
        if "chunk_end" in first:
            segment["chunk_end"] = last.get("chunk_end", last["end"])
        merged.append(segment)
    return merged


def join_text(parts: list[str]) -> str:
    text = ""
    for part in (part.strip() for part in parts):
        if not part:
            continue
        if text:
            text += text_separator(text, part)
        text += part
    return text


def text_separator(left: str, right: str) -> str:
    """Join CJK text directly and everything else with a single space."""
    if left and right and _CJK.match(left[-1]) and _CJK.match(right[0]):
        return ""
    return " "
