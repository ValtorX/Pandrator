<script lang="ts">
  import ParameterLabel from './ParameterLabel.svelte';

  let {
    policy = $bindable('auto'),
    threshold = $bindable<number | undefined>(),
    shortParagraphWords = $bindable<number | undefined>(0)
  }: {
    policy?: 'auto' | 'sentences' | 'clauses';
    threshold?: number;
    shortParagraphWords?: number;
  } = $props();
  const componentId = $props.id();
  const helpId = `${componentId}-packing-help`;
  const validThreshold = $derived(
    Number.isInteger(threshold) &&
      Number(threshold) >= 1 &&
      Number(threshold) <= 8192
  );
  const validShortParagraphWords = $derived(
    Number.isInteger(shortParagraphWords) &&
      Number(shortParagraphWords) >= 0 &&
      Number(shortParagraphWords) <= 10
  );
</script>

<fieldset class="rounded-xl border border-[var(--line)] p-4">
  <legend class="px-1 text-sm font-semibold">Sentence packing</legend>
  <div class="grid gap-4 sm:grid-cols-2">
    <label class="text-sm font-semibold">
      <ParameterLabel
        section="text"
        name="audiobook_sentence_packing"
        label="Packing mode"
        description="Pandrator groups the sentences detected by wtpsplit into narration blocks. Prefer whole sentences starts a new block when the next sentence will not fit. A sentence too long for an empty block still splits at clauses or other suitable boundaries. Allow clause packing can combine those pieces with neighbouring sentences."
      />
      <select
        bind:value={policy}
        class="input mt-2 w-full"
        aria-describedby={helpId}
      >
        <option value="auto">Automatic · use the threshold</option>
        <option value="sentences">Prefer whole sentences</option>
        <option value="clauses">Allow clause packing</option>
      </select>
    </label>
    <label class="text-sm font-semibold">
      <ParameterLabel
        section="text"
        name="audiobook_sentence_packing_threshold"
        label="Whole-sentence threshold (characters)"
        description="A Pandrator packing setting, separate from wtpsplit sentence detection. In Automatic mode, a block limit at or above this many characters prefers whole sentences; smaller limits allow clause packing. Prefer whole sentences and Allow clause packing ignore this threshold."
      />
      <input
        class="input mt-2 w-full"
        type="number"
        min="1"
        max="8192"
        step="1"
        required
        bind:value={threshold}
        aria-invalid={!validThreshold}
        aria-describedby={helpId}
      />
    </label>
    <label class="text-sm font-semibold">
      <ParameterLabel
        section="text"
        name="audiobook_short_paragraph_words"
        label="Join short paragraphs (words)"
        description="A paragraph of at most this many words, such as a point-of-view name ending in a full stop (Draconia.), is read in one take with the paragraph after it, so it is not voiced alone. It never joins across a chapter or a scene break, or a paragraph with quotation marks or opening dialogue dashes. A heading-style paragraph (a short line with no closing punctuation, or a spaced-dash time — place line) is never joined. 0 turns it off. The join has no effect while sentence appending, which joins short sentences, is off."
      />
      <input
        class="input mt-2 w-full"
        type="number"
        min="0"
        max="10"
        step="1"
        required
        bind:value={shortParagraphWords}
        aria-invalid={!validShortParagraphWords}
        aria-describedby={helpId}
      />
    </label>
  </div>
  {#if !validThreshold}
    <p role="alert" class="mt-2 text-xs text-[var(--danger)]">
      Enter a whole-sentence threshold between 1 and 8,192 characters.
    </p>
  {/if}
  {#if !validShortParagraphWords}
    <p role="alert" class="mt-2 text-xs text-[var(--danger)]">
      Enter a whole number from 0 to 10 for the short-paragraph join.
    </p>
  {/if}
  <p id={helpId} class="muted mt-3 text-xs leading-relaxed">
    {policy === 'auto'
      ? 'At or above the threshold, keep sentences whole when they fit.'
      : policy === 'sentences'
        ? 'Start a new block for the next sentence when needed.'
        : 'Allow clause-sized pieces to share a block.'}
    A sentence too long for one block still splits. Existing plans keep their boundaries.
    The threshold applies only in Automatic mode. A short paragraph joins the next
    one only inside a chapter, never across a scene break, and never when either paragraph
    has quotation marks or an opening dialogue dash. A heading-style paragraph (a
    short line with no closing punctuation, or a spaced-dash time — place line) is
    never joined; 0 turns the join off.
  </p>
</fieldset>
