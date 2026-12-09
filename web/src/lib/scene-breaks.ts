import { ApiError } from './api';
import type { ApiSchema } from './api';
import { errorMessage } from './errors';

export type SceneBreakPreview = ApiSchema<'SceneBreakPreview'>;
export type SceneBreakCounts = ApiSchema<'SceneBreakCounts'>;
export type SceneBreakSkipReason = ApiSchema<'SceneBreakSkipped'>['reason'];
export type SceneMarkKey = ApiSchema<'SceneBreakMarkResult'>['mark'];
export type SceneBreakProposalSkip = NonNullable<
  ApiSchema<'SceneBreakProposal'>['skipped']
>;

/** A row the model proposes as a scene opening, as the dialog lists it. */
export type SceneBreakProposalRow = {
  /** The opening row's id, which is what an apply accepts. */
  segmentId: string;
  /** The opening's zero-based ordinal; display ordinal + 1. */
  ordinal: number;
  text: string;
  reason: string;
  breakBlock: {
    segmentId: string;
    ordinal: number;
    text: string;
    alreadyMarked: boolean;
  } | null;
  skippedReason: SceneBreakProposalSkip | null;
  acceptable: boolean;
};

/** The preview's proposals in book order. */
export function sceneBreakProposals(
  preview: SceneBreakPreview
): SceneBreakProposalRow[] {
  return preview.proposals
    .map((item): SceneBreakProposalRow => ({
      segmentId: item.segment_id,
      ordinal: item.ordinal,
      text: item.text,
      reason: item.reason,
      breakBlock: item.break_block
        ? {
            segmentId: item.break_block.segment_id,
            ordinal: item.break_block.ordinal,
            text: item.break_block.text,
            alreadyMarked: item.break_block.already_marked
          }
        : null,
      skippedReason: item.skipped ?? null,
      acceptable: item.acceptable
    }))
    .sort((a, b) => a.ordinal - b.ordinal);
}

export function proposalSkipLabel(reason: SceneBreakProposalSkip): string {
  switch (reason) {
    case 'first_block':
      return 'First block of the book, so no block before it can carry a break';
    case 'after_chapter_title':
      return 'Follows a chapter title, which already has its own pause';
    case 'break_already_marked':
      return 'The block before it already carries a scene break';
  }
}

/** The ticked proposals an apply accepts: acceptable ones only, in book order. */
export function acceptedProposalIds(
  preview: SceneBreakPreview,
  ticked: ReadonlySet<string>
): string[] {
  return sceneBreakProposals(preview)
    .filter((item) => item.acceptable && ticked.has(item.segmentId))
    .map((item) => item.segmentId);
}

/** What the Mark button writes: the rule's marks still to set plus the ticked proposals. */
export function sceneMarkTotal(
  preview: SceneBreakPreview,
  ticked: ReadonlySet<string>
): number {
  return preview.counts.to_mark + acceptedProposalIds(preview, ticked).length;
}

export type ChapterRangeInput =
  | { range: { firstChapter?: number; lastChapter?: number } }
  | { error: string };

/** The most chapters the API accepts in a range. */
const MAX_CHAPTER = 100000;

/** Reads the optional chapter fields; both empty means the whole book. */
export function chapterRangeInput(
  first: string,
  last: string
): ChapterRangeInput {
  const read = (text: string) => {
    const value = text.trim();
    if (!value) return undefined;
    return /^\d{1,6}$/.test(value) ? Number(value) : Number.NaN;
  };
  const firstChapter = read(first);
  const lastChapter = read(last);
  if (
    (firstChapter !== undefined && !(firstChapter >= 1)) ||
    (lastChapter !== undefined && !(lastChapter >= 1))
  )
    return {
      error:
        'Chapters are counted from 1; leave a field empty for the whole book.'
    };
  if (
    (firstChapter !== undefined && firstChapter > MAX_CHAPTER) ||
    (lastChapter !== undefined && lastChapter > MAX_CHAPTER)
  )
    return {
      error: `Chapter numbers go up to ${MAX_CHAPTER}; leave a field empty for the whole book.`
    };
  if (
    firstChapter !== undefined &&
    lastChapter !== undefined &&
    firstChapter > lastChapter
  )
    return { error: 'The first chapter must not come after the last chapter.' };
  return { range: { firstChapter, lastChapter } };
}

/**
 * A proposal job that will not change any more: a Job is queued, running or
 * cancel_requested until it ends as succeeded, failed or canceled.
 */
export function proposalJobEnded(status: string): boolean {
  return !['queued', 'running', 'cancel_requested'].includes(status);
}

export type SceneBreakOpening = {
  segmentId: string;
  /** The block's zero-based ordinal, as the API gives it; display ordinal + 1. */
  ordinal: number;
  kind: 'heading' | 'separator';
  text: string;
  /** Headings only: the block already carries the heading mark. */
  headingMarked: boolean;
  /** The block before the opening, which gets the scene break, if any. */
  breakBlock: {
    segmentId: string;
    ordinal: number;
    text: string;
    alreadyMarked: boolean;
  } | null;
  /** Why no break is marked before this opening, if none is. */
  skippedReason: SceneBreakSkipReason | null;
  /**
   * No break and no skip entry: the opening continues the one above it (a
   * heading right after a separator, or a separator right after another).
   */
  continues: boolean;
};

/** Each heading and separator opening in book order, joined to its break block. */
export function sceneBreakOpenings(
  preview: SceneBreakPreview
): SceneBreakOpening[] {
  const breaks = new Map(
    preview.breaks.map((item) => [item.opening_segment_id, item])
  );
  const skipped = new Map(
    preview.skipped.map((item) => [item.segment_id, item])
  );
  const openings: SceneBreakOpening[] = [
    ...preview.headings.map((item): SceneBreakOpening => ({
      segmentId: item.segment_id,
      ordinal: item.ordinal,
      kind: 'heading',
      text: item.text,
      headingMarked: item.already_marked,
      breakBlock: null,
      skippedReason: null,
      continues: false
    })),
    ...preview.separators.map((item): SceneBreakOpening => ({
      segmentId: item.segment_id,
      ordinal: item.ordinal,
      kind: 'separator',
      text: item.text,
      headingMarked: false,
      breakBlock: null,
      skippedReason: null,
      continues: false
    }))
  ];
  return openings
    .map((opening) => {
      const found = breaks.get(opening.segmentId);
      const skippedReason = skipped.get(opening.segmentId)?.reason ?? null;
      return {
        ...opening,
        breakBlock: found
          ? {
              segmentId: found.segment_id,
              ordinal: found.ordinal,
              text: found.text,
              alreadyMarked: found.already_marked
            }
          : null,
        skippedReason,
        continues: !found && !skippedReason
      };
    })
    .sort((a, b) => a.ordinal - b.ordinal);
}

export function skipReasonLabel(reason: SceneBreakSkipReason): string {
  switch (reason) {
    case 'first_block':
      return 'First block of the book, so no block before it can carry a break';
    case 'after_chapter_title':
      return 'Follows a chapter title, which already has its own pause';
    case 'after_scene_heading':
      return 'Continues the previous opening, so no second break is marked';
  }
}

function plural(count: number, one: string, many = `${one}s`) {
  return `${count} ${count === 1 ? one : many}`;
}

/** One line for the dialog: what was found and what is left to mark. */
export function sceneBreakSummary(counts: SceneBreakCounts): string {
  const found = [
    plural(counts.headings, 'heading'),
    plural(counts.breaks, 'break block'),
    plural(counts.separators, 'separator row'),
    `${counts.skipped} skipped`
  ].join(', ');
  const proposals = counts.proposals
    ? ` ${plural(counts.proposals, 'proposed opening')}, ${counts.proposals_acceptable} acceptable, none marked until ticked.`
    : '';
  return `${found}. ${plural(counts.marks, 'mark')} in all: ${counts.already_marked} already set, ${counts.to_mark} to mark.${proposals}`;
}

export function sceneMarkLabel(key: SceneMarkKey): string {
  return key === 'scene_break_after' ? 'Scene break after' : 'Scene heading';
}

export type SceneBreakFailure = {
  kind:
    | 'changed'
    | 'proposals_changed'
    | 'no_plan'
    | 'provider_required'
    | 'running'
    | 'other';
  message: string;
};

/** Sorts a refused preview, apply or proposal request into the remedy the dialog shows. */
export function sceneBreakFailure(error: unknown): SceneBreakFailure {
  if (error instanceof ApiError) {
    if (error.status === 409 && error.code === 'scene_breaks_changed')
      return { kind: 'changed', message: error.message };
    if (error.status === 409 && error.code === 'scene_break_proposals_changed')
      return { kind: 'proposals_changed', message: error.message };
    if (error.status === 409 && error.code === 'scene_break_proposals_running')
      return { kind: 'running', message: error.message };
    if (error.status === 422 && error.code === 'llm_provider_required')
      return { kind: 'provider_required', message: error.message };
    if (error.status === 404)
      return { kind: 'no_plan', message: error.message };
  }
  return { kind: 'other', message: errorMessage(error) };
}
