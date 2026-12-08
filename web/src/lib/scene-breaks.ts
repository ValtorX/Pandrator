import { ApiError } from './api';
import type { ApiSchema } from './api';
import { errorMessage } from './errors';

export type SceneBreakPreview = ApiSchema<'SceneBreakPreview'>;
export type SceneBreakCounts = ApiSchema<'SceneBreakCounts'>;
export type SceneBreakSkipReason = ApiSchema<'SceneBreakSkipped'>['reason'];
export type SceneMarkKey = ApiSchema<'SceneBreakMarkResult'>['mark'];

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
  return `${found}. ${plural(counts.marks, 'mark')} in all: ${counts.already_marked} already set, ${counts.to_mark} to mark.`;
}

export function sceneMarkLabel(key: SceneMarkKey): string {
  return key === 'scene_break_after' ? 'Scene break after' : 'Scene heading';
}

export type SceneBreakFailure = {
  kind: 'changed' | 'no_plan' | 'other';
  message: string;
};

/** Sorts a refused preview or apply into the remedy the dialog shows. */
export function sceneBreakFailure(error: unknown): SceneBreakFailure {
  if (error instanceof ApiError) {
    if (error.status === 409 && error.code === 'scene_breaks_changed')
      return { kind: 'changed', message: error.message };
    if (error.status === 404)
      return { kind: 'no_plan', message: error.message };
  }
  return { kind: 'other', message: errorMessage(error) };
}
