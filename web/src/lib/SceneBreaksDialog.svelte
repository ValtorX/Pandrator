<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { ApiMutationAttempt } from './api';
  import { sceneBreakApi, type SceneBreakApplyResult } from './domain-api';
  import { modalFocus } from './modal-focus';
  import {
    sceneBreakFailure,
    sceneBreakOpenings,
    sceneBreakSummary,
    skipReasonLabel,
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
  const openings = $derived(preview ? sceneBreakOpenings(preview) : []);
  const nothingToMark = $derived(preview ? preview.counts.to_mark === 0 : true);
  onMount(() => {
    void load();
  });
  onDestroy(() => controller?.abort());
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
        attempt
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
      Finds the separator and heading-style rows in the active speech plan.
      Marking keeps every block, its recordings and its speaker plan; it only
      sets the scene pause before each opening and the heading pause after each
      heading line. Marking clears the plan’s review, so review it again
      afterwards. Nothing is written until you apply.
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
          {preview.counts.marks
            ? 'Every scene break found is already marked. There is nothing left to mark.'
            : openings.length
              ? 'Openings were found, but none needs a break mark. There is nothing to mark.'
              : 'No scene breaks were found. There is nothing to mark.'}
        </p>{/if}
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
                <span class="muted text-xs"
                  >{opening.kind === 'heading' ? 'Heading' : 'Separator'} · segment
                  {opening.ordinal + 1}</span
                >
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
        {result.already_set_count === 1 ? 'was' : 'were'} already set. Each row’s
        options show its marks, and you can clear one there.
      </p>{/if}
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
          : `Mark ${preview?.counts.to_mark ?? 0} ${preview?.counts.to_mark === 1 ? 'scene mark' : 'scene marks'}`}
      </button>
    </div>
  </div>
</div>
