import { describe, expect, it } from "vitest";

import type { TranscriptSegment } from "$lib/api/types";
import { mergeSpeakerTurns, textSeparator } from "./asset-page.helpers";

function segment(
  start: number,
  end: number,
  speaker: string,
  text: string,
  extra: Partial<TranscriptSegment> = {},
): TranscriptSegment {
  return { start, end, speaker, text, ...extra };
}

describe("mergeSpeakerTurns", () => {
  it("merges consecutive same-speaker segments but keeps each original as a part", () => {
    const first = segment(0, 10, "SPEAKER_00", "We should ship Friday. ", {
      chunk_start: 0,
      chunk_end: 10,
    });
    const second = segment(10, 25, "SPEAKER_00", "QA is almost done.", {
      chunk_start: 10,
      chunk_end: 25,
    });
    const reply = segment(25, 30, "SPEAKER_01", "Agreed.");
    const again = segment(30, 40, "SPEAKER_00", "Thanks.");

    const turns = mergeSpeakerTurns([first, second, reply, again]);

    expect(turns).toHaveLength(3);
    expect(turns[0]).toMatchObject({
      start: 0,
      end: 25,
      chunk_start: 0,
      chunk_end: 25,
      speaker: "SPEAKER_00",
      text: "We should ship Friday. QA is almost done.",
    });
    expect(turns[0].parts[0]).toBe(first);
    expect(turns[0].parts[1]).toBe(second);
    expect(turns[1].parts).toEqual([reply]);
    expect(turns[2].parts).toEqual([again]);
  });

  it("treats the displayed speaker name as the speaker", () => {
    const turns = mergeSpeakerTurns([
      segment(0, 5, "SPEAKER_00", "A", { speaker_name: "Maya" }),
      segment(5, 9, "SPEAKER_03", "B", { speaker_name: "Maya" }),
    ]);

    expect(turns).toHaveLength(1);
    expect(turns[0]).toMatchObject({ start: 0, end: 9, text: "A B" });
  });

  it("skips blank segments so they do not split a turn", () => {
    const turns = mergeSpeakerTurns([
      segment(0, 5, "SPEAKER_00", "Before."),
      segment(5, 6, "SPEAKER_01", "  "),
      segment(6, 9, "SPEAKER_00", "After."),
    ]);

    expect(turns).toHaveLength(1);
    expect(turns[0].parts.map((part) => part.text)).toEqual([
      "Before.",
      "After.",
    ]);
  });

  it("joins Chinese text without inserting spaces", () => {
    const [turn] = mergeSpeakerTurns([
      segment(0, 5, "SPEAKER_00", "我们先看报名表。"),
      segment(5, 9, "SPEAKER_00", "然后筛选患者。"),
      segment(9, 12, "SPEAKER_00", "ECF table 要上传。"),
    ]);

    expect(turn.text).toBe("我们先看报名表。然后筛选患者。 ECF table 要上传。");
    expect(textSeparator("报名表。", "然后")).toBe("");
    expect(textSeparator("Hello", "你好")).toBe(" ");
  });
});
