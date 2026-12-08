import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { test } from 'node:test';
import { build } from 'esbuild';

const bundle = await build({
  stdin: {
    contents:
      "export * from './src/lib/scene-breaks'; export { sceneBreakApi } from './src/lib/domain-api'; export { ApiMutationAttempt, ApiError } from './src/lib/api';",
    resolveDir: process.cwd(),
    loader: 'ts'
  },
  bundle: true,
  write: false,
  format: 'esm',
  platform: 'browser'
});
const {
  ApiError,
  ApiMutationAttempt,
  sceneBreakApi,
  sceneBreakFailure,
  sceneBreakOpenings,
  sceneBreakSummary,
  sceneMarkLabel,
  skipReasonLabel
} = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const row = (segment_id, ordinal, text) => ({ segment_id, ordinal, text });
const preview = {
  session_id: 'project',
  plan_revision_id: 'revision',
  detection_hash: 'sb1:hash',
  counts: {
    headings: 2,
    breaks: 2,
    separators: 1,
    skipped: 1,
    marks: 4,
    already_marked: 1,
    to_mark: 3
  },
  headings: [
    { ...row('h1', 1, 'Saturday Afternoon — Anna.'), already_marked: false },
    {
      ...row('h2', 5, 'Monday morning — The harbour.'),
      already_marked: true
    },
    // A heading right after the separator continues its opening: no break, no skip.
    { ...row('h3', 9, 'Tuesday evening — Anna.'), already_marked: false }
  ],
  breaks: [
    {
      ...row('b1', 4, 'He left the library.'),
      already_marked: true,
      opening_segment_id: 'h2',
      opening_ordinal: 5,
      opening_kind: 'heading'
    },
    {
      ...row('b2', 7, 'She ate in silence.'),
      already_marked: false,
      opening_segment_id: 's1',
      opening_ordinal: 8,
      opening_kind: 'separator'
    }
  ],
  separators: [row('s1', 8, '* * *')],
  skipped: [
    {
      ...row('h1', 1, 'Saturday Afternoon — Anna.'),
      opening_kind: 'heading',
      reason: 'after_chapter_title'
    }
  ]
};

test('openings join each break to its heading or separator in book order', () => {
  const openings = sceneBreakOpenings(preview);
  assert.deepEqual(
    openings.map((item) => [item.segmentId, item.kind, item.ordinal]),
    [
      ['h1', 'heading', 1],
      ['h2', 'heading', 5],
      ['s1', 'separator', 8],
      ['h3', 'heading', 9]
    ]
  );
  assert.equal(openings[0].breakBlock, null);
  assert.equal(openings[0].skippedReason, 'after_chapter_title');
  assert.equal(openings[1].headingMarked, true);
  assert.deepEqual(openings[1].breakBlock, {
    segmentId: 'b1',
    ordinal: 4,
    text: 'He left the library.',
    alreadyMarked: true
  });
  assert.equal(openings[2].breakBlock.segmentId, 'b2');
  assert.equal(openings[2].skippedReason, null);
  assert.deepEqual(
    openings.map((item) => item.continues),
    [false, false, false, true]
  );
  assert.equal(openings[3].breakBlock, null);
  assert.equal(openings[3].skippedReason, null);
});

test('labels and the summary name what was found and what is left', () => {
  assert.match(skipReasonLabel('first_block'), /First block/);
  assert.match(skipReasonLabel('after_chapter_title'), /chapter title/);
  assert.match(skipReasonLabel('after_scene_heading'), /previous opening/);
  assert.equal(sceneMarkLabel('scene_break_after'), 'Scene break after');
  assert.equal(sceneMarkLabel('scene_heading'), 'Scene heading');
  assert.equal(
    sceneBreakSummary(preview.counts),
    '2 headings, 2 break blocks, 1 separator row, 1 skipped. 4 marks in all: 1 already set, 3 to mark.'
  );
});

test('refusals sort into the remedies the dialog shows', () => {
  assert.equal(
    sceneBreakFailure(
      new ApiError(409, 'scene_breaks_changed', 'Preview again')
    ).kind,
    'changed'
  );
  assert.equal(
    sceneBreakFailure(new ApiError(409, 'revision_conflict', 'Stale')).kind,
    'other'
  );
  // A 404 keeps the server's own words: no plan, or a project that is gone.
  assert.deepEqual(
    sceneBreakFailure(new ApiError(404, 'not_found', 'Project not found.')),
    { kind: 'no_plan', message: 'Project not found.' }
  );
  assert.deepEqual(sceneBreakFailure(new Error('boom')), {
    kind: 'other',
    message: 'boom'
  });
});

test('preview and apply post to the scene break routes and replay an unchanged apply', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, request) => {
    requests.push({ url: String(url), request });
    return Response.json({});
  });
  await sceneBreakApi.preview('project one');
  const attempt = new ApiMutationAttempt();
  await sceneBreakApi.apply('project one', 'sb1:hash', attempt);
  await sceneBreakApi.apply('project one', 'sb1:hash', attempt);
  await sceneBreakApi.apply('project one', 'sb1:other', attempt);

  for (const { request } of requests) assert.equal(request.method, 'POST');
  assert.ok(
    requests[0].url.endsWith('/sessions/project%20one/scene-breaks/preview')
  );
  for (const { url } of requests.slice(1))
    assert.ok(url.endsWith('/sessions/project%20one/scene-breaks/apply'));
  assert.deepEqual(JSON.parse(requests[1].request.body), {
    detection_hash: 'sb1:hash'
  });
  assert.deepEqual(JSON.parse(requests[3].request.body), {
    detection_hash: 'sb1:other'
  });
  const keys = requests
    .slice(1)
    .map(({ request }) => request.headers.get('Idempotency-Key'));
  assert.ok(keys.every(Boolean));
  assert.equal(keys[0], keys[1]);
  assert.notEqual(keys[1], keys[2]);
});
