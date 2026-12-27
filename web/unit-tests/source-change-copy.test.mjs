import assert from 'node:assert/strict';
import test from 'node:test';
import {
  sourceChangeAppliedMessage,
  sourceChangeDialogCopy
} from '../src/lib/source-change-copy.ts';

test('non-destructive primary replacement shows preserved-work dialog and status copy', () => {
  const copy = sourceChangeDialogCopy('primary', 'asset-2', false, true);
  assert.equal(copy.heading, 'Replace source without resetting?');
  assert.equal(copy.confirmLabel, 'Replace source');
  assert.equal(copy.showResetCounts, false);
  assert.match(copy.body, /same extracted text/i);
  assert.match(copy.body, /will be kept/i);

  assert.equal(
    sourceChangeAppliedMessage(
      'primary',
      'asset-2',
      { unchanged: false, text_unchanged: true },
      false
    ),
    'Source updated. The text is unchanged, so existing text versions, speech plans and generated takes were kept.'
  );
  assert.equal(
    sourceChangeAppliedMessage(
      'primary',
      'asset-2',
      { unchanged: true, text_unchanged: true },
      false
    ),
    'Source is unchanged; existing work was kept.'
  );
  assert.equal(
    sourceChangeAppliedMessage(
      'primary',
      'asset-2',
      { unchanged: true, text_unchanged: false },
      true
    ),
    'Source is unchanged; existing work was kept.'
  );
});

test('non-destructive primary attach without unchanged text shows neutral attach copy', () => {
  const copy = sourceChangeDialogCopy('primary', 'asset-1', false, false);
  assert.equal(copy.heading, 'Use this primary source?');
  assert.equal(copy.confirmLabel, 'Use source');
  assert.equal(copy.showResetCounts, false);
  assert.doesNotMatch(copy.body, /same extracted text/i);
  assert.doesNotMatch(copy.body, /will be removed/i);

  assert.equal(
    sourceChangeAppliedMessage(
      'primary',
      'asset-1',
      { unchanged: false, text_unchanged: false },
      false
    ),
    'Source updated.'
  );
});

test('destructive primary replacement and removal keep reset warning copy', () => {
  const replace = sourceChangeDialogCopy('primary', 'asset-2', true, false);
  assert.equal(replace.heading, 'Replace source and reset this project?');
  assert.equal(replace.confirmLabel, 'Replace source and reset');
  assert.equal(replace.showResetCounts, true);
  assert.match(replace.body, /will be removed/i);

  assert.equal(
    sourceChangeAppliedMessage(
      'primary',
      'asset-2',
      { unchanged: false, text_unchanged: false },
      true
    ),
    'Source replaced. The previous derived workflow has been reset.'
  );

  const remove = sourceChangeDialogCopy('primary', null, true, false);
  assert.equal(remove.heading, 'Remove source and reset this project?');
  assert.equal(remove.confirmLabel, 'Remove source and reset');
  assert.equal(remove.showResetCounts, true);
  assert.equal(
    sourceChangeAppliedMessage('primary', null, { unchanged: false }, true),
    'Source removed and derived workflow reset.'
  );
});

test('associated media change keeps recording copy', () => {
  const media = sourceChangeDialogCopy('media', 'media-2', false, false);
  assert.equal(media.heading, 'Use this associated recording?');
  assert.equal(media.confirmLabel, 'Use recording');
  assert.equal(media.showResetCounts, false);
  assert.match(
    sourceChangeAppliedMessage('media', 'media-2', { unchanged: false }, false),
    /Associated recording updated/
  );
});
