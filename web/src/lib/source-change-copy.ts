export type SourceChangeDialogCopy = {
  heading: string;
  body: string;
  confirmLabel: string;
  showResetCounts: boolean;
};

export function sourceChangeDialogCopy(
  role: 'primary' | 'media',
  sourceId: string | null,
  destructive: boolean,
  textUnchanged = false
): SourceChangeDialogCopy {
  if (role === 'media') {
    return {
      heading: sourceId
        ? 'Use this associated recording?'
        : 'Remove the associated recording?',
      body: 'Subtitle text, corrections, translations, speech plans and reusable raw takes will be kept. Results tied to the old recording’s timing or soundtrack will need regeneration.',
      confirmLabel: sourceId ? 'Use recording' : 'Remove recording',
      showResetCounts: false
    };
  }
  if (sourceId && !destructive) {
    if (textUnchanged) {
      return {
        heading: 'Replace source without resetting?',
        body: 'The replacement source has the same extracted text as the current source. Existing derived text versions, speech plans, generated takes, assemblies and exports will be kept.',
        confirmLabel: 'Replace source',
        showResetCounts: false
      };
    }
    return {
      heading: 'Use this primary source?',
      body: 'This source will be attached as the project’s primary input.',
      confirmLabel: 'Use source',
      showResetCounts: false
    };
  }
  return {
    heading: sourceId
      ? 'Replace source and reset this project?'
      : 'Remove source and reset this project?',
    body: 'The current source’s derived text versions, speech plans, generated takes, assemblies and exports will be removed from this project. This cannot be undone.',
    confirmLabel: sourceId
      ? 'Replace source and reset'
      : 'Remove source and reset',
    showResetCounts: true
  };
}

export function sourceChangeAppliedMessage(
  role: 'primary' | 'media',
  sourceId: string | null,
  result: { unchanged?: boolean; text_unchanged?: boolean },
  wasDestructive = true
): string {
  if (role === 'media') {
    return 'Associated recording updated. Text and reusable speech are preserved; recording-dependent results require regeneration.';
  }
  if (!sourceId) return 'Source removed and derived workflow reset.';
  if (result.unchanged) {
    return 'Source is unchanged; existing work was kept.';
  }
  if (result.text_unchanged) {
    return 'Source updated. The text is unchanged, so existing text versions, speech plans and generated takes were kept.';
  }
  if (!wasDestructive) {
    return 'Source updated.';
  }
  return 'Source replaced. The previous derived workflow has been reset.';
}
