<script lang="ts">
  import type { TranscriptSegment } from "$lib/api/types";
  import { formatTime } from "$lib/formatting/date-time";
  import {
    activeTranscriptSegmentIndex,
    mergeSpeakerTurns,
    segmentMediaEnd,
    segmentMediaStart,
    textSeparator,
    type SpeakerTurn,
  } from "../asset-page.helpers";

  export let segments: TranscriptSegment[] = [];
  export let currentTime = 0;
  export let onSeek: (segment: TranscriptSegment) => void = () => {};
  export let onEditSpeaker: (
    event: MouseEvent,
    segment: TranscriptSegment,
  ) => void = () => {};

  let transcriptEl: HTMLElement | null = null;
  let lastScrolledTranscriptIndex = -1;

  $: turns = mergeSpeakerTurns(segments);
  $: activeSegmentIndex = activeTranscriptSegmentIndex(turns, currentTime);
  $: scrollActiveTranscriptIntoView(activeSegmentIndex);

  function isActive(turn: SpeakerTurn) {
    return (
      currentTime >= segmentMediaStart(turn) &&
      currentTime < segmentMediaEnd(turn)
    );
  }

  function scrollActiveTranscriptIntoView(index: number) {
    if (!transcriptEl || index < 0 || index === lastScrolledTranscriptIndex)
      return;
    lastScrolledTranscriptIndex = index;
    requestAnimationFrame(() => {
      const item = transcriptEl?.querySelector<HTMLElement>(
        `[data-segment-index="${index}"]`,
      );
      if (!transcriptEl || !item) return;
      const itemTop = item.offsetTop;
      const itemBottom = itemTop + item.offsetHeight;
      const viewTop = transcriptEl.scrollTop;
      const viewBottom = viewTop + transcriptEl.clientHeight;
      if (itemTop >= viewTop + 24 && itemBottom <= viewBottom - 24) return;
      transcriptEl.scrollTo({
        top: Math.max(0, itemTop - transcriptEl.clientHeight * 0.35),
        behavior: "smooth",
      });
    });
  }
</script>

<article class="transcript" bind:this={transcriptEl}>
  {#if turns.length}
    {#each turns as turn, index}
      <!-- svelte-ignore a11y_no_static_element_interactions -->
      <div
        class="turn"
        data-segment-index={index}
        class:active={isActive(turn)}
        on:contextmenu={(event) => onEditSpeaker(event, turn)}
      >
        <button class="row-head" on:click={() => onSeek(turn.parts[0])}>
          <strong>{turn.speaker_name ?? turn.speaker}</strong>
          <small
            >{formatTime(segmentMediaStart(turn))} - {formatTime(
              segmentMediaEnd(turn),
            )}</small
          >
        </button>
        <p class="text">
          {#each turn.parts as part, partIndex}
            {#if partIndex > 0}{textSeparator(
                turn.parts[partIndex - 1].text,
                part.text,
              )}{/if}<button
              class="part"
              title={formatTime(segmentMediaStart(part))}
              on:click={() => onSeek(part)}>{part.text.trim()}</button
            >
          {/each}
        </p>
      </div>
    {/each}
  {:else}
    <p class="muted">Completed chunks will appear here during processing.</p>
  {/if}
</article>

<style>
  .transcript {
    box-sizing: border-box;
    display: grid;
    align-content: start;
    gap: 4px;
    min-width: 0;
    min-height: 0;
    max-height: 100%;
    overflow-y: auto;
    overscroll-behavior: contain;
    padding-left: 8px;
    padding-right: 4px;
  }

  .turn {
    display: grid;
    gap: 3px;
    padding: 6px 8px;
    border: 1px solid var(--color-border-strong);
    border-radius: 6px;
    background: var(--color-surface-strong);
  }

  .turn.active {
    border-color: var(--color-accent);
    background: var(--color-accent-surface);
  }

  .row-head {
    display: flex;
    justify-content: space-between;
    gap: 8px;
    align-items: baseline;
    width: 100%;
    min-width: 0;
    padding: 0;
    border: 0;
    border-radius: 0;
    background: none;
    text-align: left;
  }

  .row-head strong {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    font-size: 12px;
  }

  .row-head small,
  .muted {
    color: var(--color-text-muted);
    font-size: 11px;
  }

  .row-head small {
    white-space: nowrap;
  }

  .text {
    margin: 0;
    line-height: 1.35;
    font-size: 13px;
  }

  /* Text pieces seek to their own time; only clicks need this precision. */
  .part {
    display: inline;
    padding: 0;
    border: 0;
    border-radius: 3px;
    background: none;
    text-align: left;
  }

  .part:hover {
    background: var(--color-accent-surface);
  }

  .muted {
    margin: 0;
  }

  @media (max-width: 980px) {
    .transcript {
      max-height: 100%;
      overflow-y: auto;
      padding-left: 0;
    }
  }
</style>
