import { flushSync, mount, tick, unmount } from "svelte";
import { describe, expect, it, vi } from "vitest";

import type { TranscriptSegment } from "$lib/api/types";
import TranscriptPane from "./TranscriptPane.svelte";

const segments: TranscriptSegment[] = [
  { start: 0, end: 10, speaker: "SPEAKER_00", text: "First sentence." },
  { start: 12, end: 20, speaker: "SPEAKER_00", text: "Second sentence." },
  { start: 20, end: 30, speaker: "SPEAKER_01", text: "A reply." },
];

describe("TranscriptPane speaker turns", () => {
  it("renders one block per speaker turn and seeks each text part to its own time", async () => {
    const target = document.createElement("div");
    const onSeek = vi.fn();
    const onEditSpeaker = vi.fn();
    document.body.append(target);
    const component = mount(TranscriptPane, {
      target,
      props: { segments, currentTime: 15, onSeek, onEditSpeaker },
    });
    await tick();

    try {
      const blocks = target.querySelectorAll("[data-segment-index]");
      expect(blocks).toHaveLength(2);
      expect(blocks[0].classList.contains("active")).toBe(true);
      expect(blocks[1].classList.contains("active")).toBe(false);

      const parts = blocks[0].querySelectorAll<HTMLButtonElement>(".part");
      expect(parts).toHaveLength(2);
      expect(blocks[0].textContent).toContain(
        "First sentence. Second sentence.",
      );

      flushSync(() => parts[1].click());
      expect(onSeek).toHaveBeenLastCalledWith(segments[1]);

      flushSync(() =>
        blocks[0].querySelector<HTMLButtonElement>(".row-head")?.click(),
      );
      expect(onSeek).toHaveBeenLastCalledWith(segments[0]);

      blocks[0].dispatchEvent(
        new MouseEvent("contextmenu", { bubbles: true, cancelable: true }),
      );
      expect(onEditSpeaker).toHaveBeenCalledOnce();
      expect(onEditSpeaker.mock.calls[0][1]).toMatchObject({
        speaker: "SPEAKER_00",
        start: 0,
        end: 20,
      });
    } finally {
      unmount(component);
      target.remove();
    }
  });
});
