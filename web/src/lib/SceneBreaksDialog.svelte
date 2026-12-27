<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { ApiMutationAttempt } from './api';
  import { sceneBreakApi, type SceneBreakApplyResult } from './domain-api';
  import { modalFocus } from './modal-focus';
  import {
    clearedOpeningIds,
    sceneBreakFailure,
    sceneBreakNotes,
    sceneBreakOpenings,
    sceneBreakSummary,
    sceneMarkLabel,
    sceneMarkTotal,
    skipReasonLabel,
    skippedOpeningIds,
    type SceneBreakFailure,
    type SceneBreakPreview
  } from './scene-breaks';
  let {
    sessionId,
    onclose,
    onapplied
  }: {
    sessionId: string;
    onclose: () => void;
    onapplied: (result: SceneBreakApplyResult) => void;
  } = $props();
  let preview = $state<SceneBreakPreview | null>(null);
  let result = $state<SceneBreakApplyResult | null>(null);
  let failure = $state<SceneBreakFailure | null>(null);
  let loading = $state(true);
  let applying = $state(false);
  let controller: AbortController | undefined;
  const attempt = new ApiMutationAttempt();
  /** Openings whose rule marks an apply leaves alone; a cleared mark starts here. */
  let unticked = $state<ReadonlySet<string>>(new Set());
  const openings = $derived(preview ? sceneBreakOpenings(preview) : []);
  const markTotal = $derived(preview ? sceneMarkTotal(preview, unticked) : 0);
  const notes = $derived(preview ? sceneBreakNotes(preview) : []);
  const skippedMarks = $derived(
    result ? result.marks.filter((mark) => mark.status === 'skipped') : []
  );
  const nothingToMark = $derived(markTotal === 0);
  onMount(() => {
    void load();
  });
  onDestroy(() => {
    controller?.abort();
  });
  function toggleOpening(segmentId: string, checked: boolean) {
    const next = new Set(unticked);
    if (checked) next.delete(segmentId);
    else next.add(segmentId);
    unticked = next;
  }
  async function load() {
    controller?.abort();
    const request = new AbortController();
    controller = request;
    loading = true;
    failure = null;
    result = null;
    try {
      const loaded = await sceneBreakApi.preview(sessionId, request.signal);
      if (request.signal.aborted) return;
      preview = loaded;
      // An opening whose mark was cleared on purpose is not written again unless ticked.
      unticked = clearedOpeningIds(loaded);
    } catch (caught) {
      if (request.signal.aborted) return;
      preview = null;
      failure = sceneBreakFailure(caught);
    } finally {
      if (!request.signal.aborted) loading = false;
    }
  }
  async function apply() {
    if (!preview || loading || applying || nothingToMark || result) return;
    applying = true;
    failure = null;
    try {
      const applied = await sceneBreakApi.apply(
        sessionId,
        preview.detection_hash,
        attempt,
        skippedOpeningIds(preview, unticked)
      );
      result = applied;
      onapplied(applied);
    } catch (caught) {
      failure = sceneBreakFailure(caught);
    } finally {
      applying = false;
    }
  }
</script>

<div class="fixed inset-0 z-[90] grid place-items-center bg-black/45 p-4">
  <div
    role="dialog"
    aria-modal="true"
    aria-labelledby="scene-breaks-title"
    use:modalFocus={{
      onclose: () => {
        if (!applying) onclose();
      }
    }}
    class="surface w-full max-w-2xl max-h-[85vh] overflow-auto rounded-2xl p-5"
  >
    <h2 id="scene-breaks-title" class="text-lg font-semibold">
      Mark scene breaks
    </h2>
    <p class="muted mt-2 text-sm">
      Finds the separator rows and the heading lines with a spaced dash (such as
      “Saturday — Anna”) in the active speech plan; a heading without a dash is
      marked only when the book is prepared, or by hand. Marking keeps every
      block, its recordings and its speaker plan; it only sets the scene pause
      before each opening and the heading pause after each heading line. Marking
      clears the plan’s review, so review it again afterwards. Nothing is
      written until you apply.
    </p>
    {#if loading}<p role="status" class="muted mt-4">
        Looking for scene breaks…
      </p>{/if}
    {#if preview}
      <p class="mt-4 text-sm" data-testid="scene-break-summary">
        {sceneBreakSummary(preview.counts)}
      </p>
      {#if nothingToMark && !result}<p
          role="status"
          class="mt-2 rounded-xl bg-[var(--surface-soft)] p-3 text-sm"
          data-testid="scene-break-nothing"
        >
          {preview.counts.to_mark
            ? 'All found scene breaks are unticked. Tick an opening to mark it.'
            : preview.counts.marks
              ? 'Every scene break found is already marked. There is nothing left to mark.'
              : openings.length
                ? 'Openings were found, but none needs a break mark. There is nothing to mark.'
                : 'No scene breaks were found. There is nothing to mark.'}
        </p>{/if}
      {#each notes as note (note)}<p
          class="muted mt-2 text-sm"
          data-testid="scene-break-note"
        >
          {note}
        </p>{/each}
      {#if openings.length}
        <ul
          class="mt-3 max-h-72 space-y-2 overflow-auto"
          aria-label="Scene openings found"
          data-testid="scene-break-list"
        >
          {#each openings as opening (opening.segmentId)}
            <li
              class="rounded-xl border border-[var(--line)] p-3 text-sm"
              data-testid="scene-break-opening"
              data-opening-kind={opening.kind}
              data-segment-number={opening.ordinal + 1}
              data-break-segment-number={opening.breakBlock
                ? opening.breakBlock.ordinal + 1
                : undefined}
              data-skip-reason={opening.skippedReason ?? undefined}
              data-continues={opening.continues ? 'true' : undefined}
            >
              <div class="flex flex-wrap items-baseline gap-2">
                {#if opening.hasMarks}<input
                    type="checkbox"
                    checked={!unticked.has(opening.segmentId)}
                    disabled={applying ||
                      Boolean(result) ||
                      opening.unsetMarks === 0}
                    onchange={(event) =>
                      toggleOpening(
                        opening.segmentId,
                        event.currentTarget.checked
                      )}
                    aria-label={`Write the scene marks of the opening at segment ${opening.ordinal + 1}`}
                    data-testid="scene-break-opening-check"
                  />{/if}
                <span class="muted text-xs"
                  >{opening.kind === 'heading' ? 'Heading' : 'Separator'} · segment
                  {opening.ordinal + 1}</span
                >
                {#if opening.cleared}<span
                    class="text-xs text-amber-800"
                    data-testid="scene-break-cleared"
                    >mark cleared earlier, unticked</span
                  >{/if}
                {#if opening.manualPause}<span
                    class="text-xs text-amber-800"
                    data-testid="scene-break-manual-pause"
                    >manual pause set, the mark has no effect</span
                  >{/if}
                {#if opening.kind === 'heading' && opening.headingMarked}<span
                    class="muted text-xs">heading already marked</span
                  >{/if}
              </div>
              <div
                class="font-semibold break-words"
                data-testid="scene-break-opening-text"
              >
                {opening.text}
              </div>
              {#if opening.breakBlock}
                <div class="muted mt-1 text-xs break-words">
                  Break after segment {opening.breakBlock.ordinal + 1}: “<span
                    data-testid="scene-break-block-text"
                    >{opening.breakBlock.text}</span
                  >”{#if opening.breakBlock.alreadyMarked}
                    · already marked{/if}
                </div>
              {:else if opening.skippedReason}
                <div class="mt-1 text-xs text-amber-800">
                  No break marked: {skipReasonLabel(opening.skippedReason)}
                </div>
              {:else if opening.continues}
                <div class="muted mt-1 text-xs">
                  Belongs to the opening above, so it has no break of its own.
                </div>
              {/if}
            </li>
          {/each}
        </ul>
      {/if}
    {/if}
    {#if result}<p
        role="status"
        class="mt-3 rounded-xl bg-[var(--surface-soft)] p-3 text-sm"
        data-testid="scene-break-result"
      >
        Marked {result.written_count}
        {result.written_count === 1 ? 'scene mark' : 'scene marks'}; {result.already_set_count}
        {result.already_set_count === 1 ? 'was' : 'were'} already set{result.skipped_count
          ? `; ${result.skipped_count} left unchanged because you unticked ${result.skipped_count === 1 ? 'its opening' : 'their openings'}`
          : ''}. Each row’s options show its marks, and you can clear one there.
      </p>
      {#if skippedMarks.length}<ul
          class="muted mt-2 space-y-1 text-xs"
          aria-label="Marks left unchanged"
          data-testid="scene-break-skipped-list"
        >
          {#each skippedMarks as mark (`${mark.segment_id}:${mark.mark}`)}<li
              data-testid="scene-break-skipped"
            >
              {sceneMarkLabel(mark.mark)}: segment {mark.ordinal + 1}, left as
              it was.
            </li>{/each}
        </ul>{/if}{/if}
    {#if failure?.kind === 'changed'}
      <p role="alert" class="mt-3 text-sm text-red-700">{failure.message}</p>
      <button class="btn mt-2" disabled={loading} onclick={() => void load()}
        >Preview again</button
      >
    {:else if failure?.kind === 'no_plan'}
      <p role="alert" class="mt-3 text-sm text-red-700">{failure.message}</p>
    {:else if failure}
      <p role="alert" class="mt-3 text-sm text-red-700">{failure.message}</p>
      <button class="btn mt-2" disabled={loading} onclick={() => void load()}
        >Preview again</button
      >
    {/if}
    <div class="mt-5 flex flex-wrap justify-end gap-2">
      <button class="btn" disabled={applying} onclick={onclose}
        >{result ? 'Close' : 'Cancel'}</button
      >
      <button
        class="btn btn-primary"
        disabled={applying ||
          loading ||
          !preview ||
          nothingToMark ||
          Boolean(result) ||
          failure?.kind === 'changed' ||
          failure?.kind === 'no_plan'}
        onclick={() => void apply()}
      >
        {applying
          ? 'Marking…'
          : `Mark ${markTotal} ${markTotal === 1 ? 'scene mark' : 'scene marks'}`}
      </button>
    </div>
  </div>
</div>
