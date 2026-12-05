from stt_vault.processing.exports import to_ai_text, to_hyperaudio_html, to_srt
from stt_vault.processing.speaker_turns import merge_speaker_turns


def test_merge_joins_consecutive_segments_and_spans_first_start_to_last_end() -> None:
    merged = merge_speaker_turns(
        [
            {
                "start": 0.0,
                "end": 10.0,
                "chunk_start": 0.0,
                "chunk_end": 10.0,
                "speaker": "SPEAKER_00",
                "speaker_name": "Maya",
                "text": "We should ship Friday. ",
            },
            {
                "start": 10.0,
                "end": 25.0,
                "chunk_start": 10.0,
                "chunk_end": 25.0,
                "speaker": "SPEAKER_00",
                "speaker_name": "Maya",
                "text": "QA is almost done.",
            },
            {"start": 25.0, "end": 30.0, "speaker": "SPEAKER_01", "text": "Agreed."},
            {"start": 30.0, "end": 40.0, "speaker": "SPEAKER_00", "text": "Thanks."},
        ]
    )

    assert merged == [
        {
            "start": 0.0,
            "end": 25.0,
            "chunk_start": 0.0,
            "chunk_end": 25.0,
            "speaker": "SPEAKER_00",
            "speaker_name": "Maya",
            "text": "We should ship Friday. QA is almost done.",
        },
        {"start": 25.0, "end": 30.0, "speaker": "SPEAKER_01", "text": "Agreed."},
        {"start": 30.0, "end": 40.0, "speaker": "SPEAKER_00", "text": "Thanks."},
    ]


def test_merge_treats_the_displayed_name_as_the_speaker() -> None:
    merged = merge_speaker_turns(
        [
            {
                "start": 0.0,
                "end": 5.0,
                "speaker": "SPEAKER_00",
                "speaker_name": "Maya",
                "text": "A",
            },
            {
                "start": 5.0,
                "end": 9.0,
                "speaker": "SPEAKER_03",
                "speaker_name": "Maya",
                "text": "B",
            },
        ]
    )

    assert [(item["start"], item["end"], item["text"]) for item in merged] == [(0.0, 9.0, "A B")]


def test_merge_skips_blank_segments_so_they_do_not_split_a_turn() -> None:
    merged = merge_speaker_turns(
        [
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00", "text": "Before."},
            {"start": 5.0, "end": 6.0, "speaker": "SPEAKER_01", "text": "  "},
            {"start": 6.0, "end": 9.0, "speaker": "SPEAKER_00", "text": "After."},
        ]
    )

    assert [item["text"] for item in merged] == ["Before. After."]


def test_merge_joins_chinese_text_without_inserting_spaces() -> None:
    merged = merge_speaker_turns(
        [
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00", "text": "我们先看报名表。"},
            {"start": 5.0, "end": 9.0, "speaker": "SPEAKER_00", "text": "然后筛选患者。"},
            {"start": 9.0, "end": 12.0, "speaker": "SPEAKER_00", "text": "ECF table 要上传。"},
        ]
    )

    assert merged[0]["text"] == "我们先看报名表。然后筛选患者。 ECF table 要上传。"


def test_merge_does_not_mutate_input_segments() -> None:
    first = {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00", "text": "One."}
    second = {"start": 5.0, "end": 9.0, "speaker": "SPEAKER_00", "text": "Two."}

    merge_speaker_turns([first, second])

    assert first == {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00", "text": "One."}
    assert second["text"] == "Two."


def test_ai_text_without_speech_is_a_single_newline() -> None:
    assert to_ai_text([{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00", "text": " "}]) == "\n"


def test_hyperaudio_merges_a_turn_into_one_paragraph_with_per_segment_timing() -> None:
    page = to_hyperaudio_html(
        "meeting.mp4",
        [
            {"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00", "text": "One."},
            {"start": 10.0, "end": 20.0, "speaker": "SPEAKER_00", "text": "Two <b>."},
            {"start": 20.0, "end": 30.0, "speaker": "SPEAKER_01", "text": "Three."},
        ],
    )

    assert page.count("<p>") == 2
    assert (
        '<p><span class="speaker" data-m="0" data-d="0">SPEAKER_00: </span>'
        '<span data-m="0" data-d="10000">One.</span> '
        '<span data-m="10000" data-d="10000">Two &lt;b&gt;.</span></p>'
    ) in page


def test_subtitle_exports_keep_one_cue_per_segment() -> None:
    srt = to_srt(
        [
            {"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00", "text": "One."},
            {"start": 10.0, "end": 20.0, "speaker": "SPEAKER_00", "text": "Two."},
        ]
    )

    assert srt.count("-->") == 2
