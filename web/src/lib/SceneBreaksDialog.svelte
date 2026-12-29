<script lang="ts">
  import { onDestroy, onMount } from 'svelte';
  import { ApiMutationAttempt } from './api';
  import {
    jobApi,
    sceneBreakApi,
    type SceneBreakApplyResult
  } from './domain-api';
  import { modalFocus } from './modal-focus';
  import {
    acceptedProposalIds,
    chapterRangeInput,
    clearedOpeningIds,
    proposalJobEnded,
    proposalSkipLabel,
    sceneBreakFailure,
    sceneBreakNotes,
    sceneBreakOpenings,
    sceneBreakProposals,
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
  let ticked = $state<ReadonlySet<string>>(new Set());
  /** Openings whose rule marks an apply leaves alone; a cleared mark starts here. */
  let unticked = $state<ReadonlySet<string>>(new Set());
  let firstChapter = $state('');
  let lastChapter = $state('');
  let suggesting = $state(false);
  let suggestJobId = $state('');
  let suggestDetail = $state('');
  let cancelling = $state(false);
  let suggestFailure = $state<SceneBreakFailure | null>(null);
  let polling: AbortController | undefined;
  const openings = $derived(preview ? sceneBreakOpenings(preview) : []);
  const proposals = $derived(preview ? sceneBreakProposals(preview) : []);
  const markTotal = $derived(
    preview ? sceneMarkTotal(preview, ticked, unticked) : 0
  );
  const notes = $derived(preview ? sceneBreakNotes(preview) : []);
  const skippedMarks = $derived(
    result ? result.marks.filter((mark) => mark.status === 'skipped') : []
  );
  const nothingToMark = $derived(markTotal === 0);
  /** The server's message on the latest request, with the model that answered it. */
  const proposalNote = $derived(
    preview
      ? preview.proposal_set.model &&
        preview.proposal_set.status === 'succeeded'
        ? `${preview.proposal_set.message} Model: ${preview.proposal_set.model}.`
        : preview.proposal_set.message
      : ''
  );
  onMount(() => {
    void load().then(resumeIfRunning);
  });
  onDestroy(() => {
    controller?.abort();
    polling?.abort();
  });
  function toggleProposal(segmentId: string, checked: boolean) {
    const next = new Set(ticked);
    if (checked) next.add(segmentId);
    else next.delete(segmentId);
    ticked = next;
  }
  function toggleOpening(segmentId: string, checked: boolean) {
    const next = new Set(unticked);
    if (checked) next.delete(segmentId);
    else next.add(segmentId);
    unticked = next;
  }
  async function suggest() {
    if (suggesting || applying || loading) return;
    const input = chapterRangeInput(firstChapter, lastChapter);
    if ('error' in input) {
      suggestFailure = { kind: 'other', message: input.error };
      return;
    }
    await track('Asking the configured LLM provider…', async (waiting) => {
      // A fresh attempt per request: asking again after a finished pass is a new request.
      const queued = await sceneBreakApi.propose(
        sessionId,
        input.range,
        new ApiMutationAttempt()
      );
      await follow(queued.job_id, waiting);
    });
  }
  /** Reopening the dialog while a request is queued or running follows it again. */
  function resumeIfRunning() {
    const proposalSet = preview?.proposal_set;
    if (suggesting || proposalSet?.status !== 'running' || !proposalSet.job_id)
      return;
    const jobId = proposalSet.job_id;
    void track('Waiting for the model…', (waiting) => follow(jobId, waiting));
  }
  async function track(
    detail: string,
    task: (waiting: AbortController) => Promise<void>
  ) {
    const waiting = new AbortController();
    polling?.abort();
    polling = waiting;
    suggesting = true;
    suggestFailure = null;
    suggestJobId = '';
    cancelling = false;
    suggestDetail = detail;
    try {
      await task(waiting);
    } catch (caught) {
      if (waiting.signal.aborted) return;
      suggestFailure = sceneBreakFailure(caught);
    } finally {
      if (!waiting.signal.aborted) {
        suggesting = false;
        suggestJobId = '';
        cancelling = false;
      }
    }
  }
  async function follow(jobId: string, waiting: AbortController) {
    suggestJobId = jobId;
    let ended = false;
    for (let tick = 0; tick < 3600; tick += 1) {
      if (waiting.signal.aborted) return;
      const job = await jobApi.get(jobId, waiting.signal);
      if (!cancelling)
        suggestDetail = job.progress_detail || 'Waiting for the model…';
      if (proposalJobEnded(job.status)) {
        ended = true;
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
    if (waiting.signal.aborted) return;
    ticked = new Set();
    await load();
    if (!ended)
      suggestFailure = {
        kind: 'running',
        message:
          'The request is still running. Preview again when it has finished.'
      };
  }
  async function cancelSuggest() {
    if (!suggestJobId || cancelling) return;
    cancelling = true;
    suggestDetail = 'Cancelling the request…';
    try {
      await jobApi.cancel(suggestJobId);
    } catch (caught) {
      cancelling = false;
      suggestFailure = sceneBreakFailure(caught);
    }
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
      ticked = new Set();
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
      const accepted = acceptedProposalIds(preview, ticked);
      const jobId = preview.proposal_set.job_id;
      const applied = await sceneBreakApi.apply(
        sessionId,
        preview.detection_hash,
        attempt,
        accepted.length && jobId ? { jobId, segmentIds: accepted } : undefined,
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
                : 'No scene breaks were found. There is nothing to mark.'}{preview
            .counts.proposals_acceptable
            ? ' Tick a proposed break below to mark it.'
            : ''}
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
                    class="text-xs text-[var(--warning)]"
                    data-testid="scene-break-cleared"
                    >mark cleared earlier, unticked</span
                  >{/if}
                {#if opening.manualPause}<span
                    class="text-xs text-[var(--warning)]"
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
                <div class="mt-1 text-xs text-[var(--warning)]">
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
      <section
        class="mt-5 border-t border-[var(--line)] pt-4"
        data-testid="scene-break-suggest"
        aria-labelledby="scene-break-suggest-title"
      >
        <h3 id="scene-break-suggest-title" class="text-sm font-semibold">
          Suggest more breaks
        </h3>
        <p class="muted mt-1 text-sm">
          For a book whose scenes change with no marker. This sends the rows’
          text (up to 1,200 characters a row) to the LLM provider and default
          model set under Providers, a third party that is used and may cost.
          Suggestions are listed unticked; nothing is marked until you tick some
          and mark. Chapter k starts at the k-th chapter title; rows before the
          first belong to chapter 1, and a book without chapter titles is one
          chapter. A new request replaces the suggestions listed, so mark the
          ones you want before asking for another range.
        </p>
        <div class="mt-2 flex flex-wrap items-end gap-2">
          <label class="text-xs font-semibold"
            >First chapter<input
              class="input mt-1 w-24"
              inputmode="numeric"
              placeholder="all"
              bind:value={firstChapter}
              disabled={suggesting}
              data-testid="scene-break-first-chapter"
            /></label
          >
          <label class="text-xs font-semibold"
            >Last chapter<input
              class="input mt-1 w-24"
              inputmode="numeric"
              placeholder="all"
              bind:value={lastChapter}
              disabled={suggesting}
              data-testid="scene-break-last-chapter"
            /></label
          >
          <button
            class="btn"
            disabled={suggesting || applying || loading}
            onclick={() => void suggest()}
            data-testid="scene-break-suggest-button"
            >{suggesting ? 'Asking…' : 'Suggest breaks'}</button
          >
          {#if suggesting && suggestJobId}<button
              class="btn"
              disabled={cancelling}
              data-testid="scene-break-cancel-button"
              onclick={() => void cancelSuggest()}>Cancel request</button
            >{/if}
        </div>
        {#if suggesting}<p
            role="status"
            class="muted mt-2 text-sm"
            data-testid="scene-break-suggest-status"
          >
            {cancelling ? 'Cancelling the request…' : suggestDetail}
          </p>{/if}
        {#if suggestFailure}
          <p
            role="alert"
            class="mt-2 text-sm text-[var(--danger)]"
            data-testid="scene-break-suggest-failure"
            data-failure-kind={suggestFailure.kind}
          >
            {suggestFailure.message}
          </p>
          {#if suggestFailure.kind === 'running'}<button
              class="btn mt-2"
              disabled={loading || suggesting}
              onclick={() => {
                suggestFailure = null;
                void load().then(resumeIfRunning);
              }}>Preview again</button
            >{/if}
        {/if}
        {#if !suggesting && preview.proposal_set.status !== 'none'}<p
            role="status"
            class="mt-2 text-sm"
            data-testid="scene-break-proposal-status"
            data-proposal-status={preview.proposal_set.status}
          >
            {proposalNote}
          </p>{/if}
        {#if proposals.length}
          <ul
            class="mt-3 max-h-72 space-y-2 overflow-auto"
            aria-label="Proposed scene breaks"
            data-testid="scene-break-proposal-list"
          >
            {#each proposals as proposal (proposal.segmentId)}
              <li
                class="rounded-xl border border-[var(--line)] p-3 text-sm"
                data-testid="scene-break-proposal"
                data-segment-id={proposal.segmentId}
                data-segment-number={proposal.ordinal + 1}
                data-break-segment-number={proposal.breakBlock
                  ? proposal.breakBlock.ordinal + 1
                  : undefined}
                data-skip-reason={proposal.skippedReason ?? undefined}
              >
                <label class="flex items-start gap-3">
                  <input
                    type="checkbox"
                    class="mt-1"
                    disabled={!proposal.acceptable ||
                      applying ||
                      Boolean(result)}
                    checked={ticked.has(proposal.segmentId)}
                    onchange={(event) =>
                      toggleProposal(
                        proposal.segmentId,
                        event.currentTarget.checked
                      )}
                    aria-label={`Mark a scene break before segment ${proposal.ordinal + 1}`}
                  />
                  <span class="min-w-0 flex-1">
                    <span class="flex flex-wrap items-baseline gap-2">
                      <span class="muted text-xs"
                        >Proposed opening · segment {proposal.ordinal + 1}</span
                      >
                      {#if proposal.breakBlock?.cleared}<span
                          class="text-xs text-[var(--warning)]"
                          data-testid="scene-break-proposal-cleared"
                          >mark cleared earlier</span
                        >{/if}
                      {#if proposal.breakBlock?.manualPause}<span
                          class="text-xs text-[var(--warning)]"
                          data-testid="scene-break-proposal-manual-pause"
                          >manual pause set, the mark has no effect</span
                        >{/if}
                    </span>
                    <span
                      class="block font-semibold break-words"
                      data-testid="scene-break-proposal-text"
                      >{proposal.text}</span
                    >
                    <span
                      class="muted block text-xs break-words"
                      data-testid="scene-break-proposal-reason"
                      >{proposal.reason || 'No reason given.'}</span
                    >
                    {#if proposal.breakBlock}<span
                        class="muted mt-1 block text-xs break-words"
                        >Break after segment {proposal.breakBlock.ordinal + 1}:
                        “<span data-testid="scene-break-proposal-block-text"
                          >{proposal.breakBlock.text}</span
                        >”</span
                      >{/if}
                    {#if proposal.skippedReason}<span
                        class="mt-1 block text-xs text-[var(--warning)]"
                        >Cannot be accepted: {proposalSkipLabel(
                          proposal.skippedReason
                        )}</span
                      >{/if}
                  </span>
                </label>
              </li>
            {/each}
          </ul>
        {/if}
      </section>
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
    {#if failure?.kind === 'changed' || failure?.kind === 'proposals_changed'}
      <p role="alert" class="mt-3 text-sm text-[var(--danger)]">
        {failure.message}
      </p>
      <button
        class="btn mt-2"
        disabled={loading}
        onclick={() => void load().then(resumeIfRunning)}>Preview again</button
      >
    {:else if failure?.kind === 'no_plan'}
      <p role="alert" class="mt-3 text-sm text-[var(--danger)]">
        {failure.message}
      </p>
    {:else if failure}
      <p role="alert" class="mt-3 text-sm text-[var(--danger)]">
        {failure.message}
      </p>
      <button
        class="btn mt-2"
        disabled={loading}
        onclick={() => void load().then(resumeIfRunning)}>Preview again</button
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
          suggesting ||
          failure?.kind === 'changed' ||
          failure?.kind === 'proposals_changed' ||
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
