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
  acceptedProposalIds,
  chapterRangeInput,
  proposalJobEnded,
  proposalSkipLabel,
  sceneBreakApi,
  sceneBreakFailure,
  sceneBreakOpenings,
  sceneBreakProposals,
  sceneBreakSummary,
  sceneMarkLabel,
  sceneMarkTotal,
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
    to_mark: 3,
    proposals: 0,
    proposals_acceptable: 0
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
  ],
  proposals: [],
  proposal_set: {
    job_id: null,
    status: 'none',
    message: 'No scene-break proposals have been asked for yet.',
    model: null,
    plan_revision_id: null,
    first_chapter: null,
    last_chapter: null,
    chapter_count: null
  }
};

const proposed = {
  ...preview,
  counts: { ...preview.counts, proposals: 3, proposals_acceptable: 2 },
  proposals: [
    {
      ...row('p9', 20, 'The castle slept.'),
      reason: 'A new night begins.',
      break_block: {
        ...row('b9', 19, 'She waited.'),
        already_marked: false
      },
      skipped: 'break_already_marked',
      acceptable: false
    },
    {
      ...row('p3', 12, 'Weeks later, she left.'),
      reason: 'Time skip.',
      break_block: { ...row('b3', 11, 'He nodded.'), already_marked: false },
      skipped: null,
      acceptable: true
    },
    {
      ...row('p6', 15, 'Draconia.'),
      reason: 'Another viewpoint.',
      break_block: null,
      skipped: null,
      acceptable: true
    }
  ],
  proposal_set: {
    job_id: 'job-1',
    status: 'succeeded',
    message: '3 proposed openings, 2 acceptable.',
    model: 'local/test',
    plan_revision_id: 'revision',
    first_chapter: 1,
    last_chapter: 6,
    chapter_count: 20
  }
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

test('proposals are listed in book order with their break block and reason', () => {
  assert.deepEqual(sceneBreakProposals(preview), []);
  const rows = sceneBreakProposals(proposed);
  assert.deepEqual(
    rows.map((item) => [item.segmentId, item.ordinal, item.acceptable]),
    [
      ['p3', 12, true],
      ['p6', 15, true],
      ['p9', 20, false]
    ]
  );
  assert.deepEqual(rows[0].breakBlock, {
    segmentId: 'b3',
    ordinal: 11,
    text: 'He nodded.',
    alreadyMarked: false
  });
  assert.equal(rows[0].reason, 'Time skip.');
  assert.equal(rows[0].skippedReason, null);
  assert.equal(rows[2].skippedReason, 'break_already_marked');
  assert.match(proposalSkipLabel('break_already_marked'), /already carries/);
  assert.match(proposalSkipLabel('first_block'), /First block/);
  assert.match(proposalSkipLabel('after_chapter_title'), /chapter title/);
});

test('only ticked, acceptable proposals count toward the mark', () => {
  // Nothing is ticked by default: the rule's marks only.
  assert.deepEqual(acceptedProposalIds(proposed, new Set()), []);
  assert.equal(sceneMarkTotal(proposed, new Set()), 3);
  // A ticked proposal counts, in book order; one that cannot be accepted, or is unknown, never does.
  assert.deepEqual(
    acceptedProposalIds(proposed, new Set(['p6', 'p3', 'p9', 'nobody'])),
    ['p3', 'p6']
  );
  assert.equal(sceneMarkTotal(proposed, new Set(['p6', 'p9'])), 4);
  assert.equal(sceneMarkTotal(preview, new Set(['p3'])), 3);
});

test('the chapter range reads empty fields as the whole book and refuses nonsense', () => {
  assert.deepEqual(chapterRangeInput('', ' '), {
    range: { firstChapter: undefined, lastChapter: undefined }
  });
  assert.deepEqual(chapterRangeInput('1', '6'), {
    range: { firstChapter: 1, lastChapter: 6 }
  });
  assert.deepEqual(chapterRangeInput(' 2 ', ''), {
    range: { firstChapter: 2, lastChapter: undefined }
  });
  for (const [first, last] of [
    ['0', ''],
    ['x', ''],
    ['', '-1'],
    ['1.5', '']
  ])
    assert.ok('error' in chapterRangeInput(first, last), `${first}/${last}`);
  assert.match(chapterRangeInput('7', '3').error, /must not come after/);
  assert.deepEqual(chapterRangeInput('100000', '').range, {
    firstChapter: 100000,
    lastChapter: undefined
  });
  for (const [first, last] of [
    ['100001', ''],
    ['', '999999']
  ])
    assert.match(chapterRangeInput(first, last).error, /up to 100000/);
  // A Job is queued, running or cancel_requested until it ends.
  for (const status of ['running', 'queued', 'cancel_requested'])
    assert.equal(proposalJobEnded(status), false);
  for (const status of ['succeeded', 'failed', 'canceled', 'anything else'])
    assert.equal(proposalJobEnded(status), true);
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
  assert.equal(
    sceneBreakSummary(proposed.counts),
    '2 headings, 2 break blocks, 1 separator row, 1 skipped. 4 marks in all: 1 already set, 3 to mark. 3 proposed openings, 2 acceptable, none marked until ticked.'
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
  // The proposal pass's refusals each keep the server's remedy.
  assert.deepEqual(
    sceneBreakFailure(
      new ApiError(409, 'scene_break_proposals_changed', 'Preview again')
    ),
    { kind: 'proposals_changed', message: 'Preview again' }
  );
  assert.deepEqual(
    sceneBreakFailure(
      new ApiError(409, 'scene_break_proposals_running', 'Wait for job 1')
    ),
    { kind: 'running', message: 'Wait for job 1' }
  );
  assert.deepEqual(
    sceneBreakFailure(
      new ApiError(422, 'llm_provider_required', 'Configure a provider')
    ),
    { kind: 'provider_required', message: 'Configure a provider' }
  );
  assert.equal(
    sceneBreakFailure(new ApiError(422, 'validation_error', 'Range')).kind,
    'other'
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

test('apply sends the accepted proposals only when there are some', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, request) => {
    requests.push({ url: String(url), request });
    return Response.json({});
  });
  await sceneBreakApi.apply('project', 'sb1:hash', new ApiMutationAttempt(), {
    jobId: 'job-1',
    segmentIds: ['p3', 'p6']
  });
  await sceneBreakApi.apply('project', 'sb1:hash', new ApiMutationAttempt(), {
    jobId: 'job-1',
    segmentIds: []
  });
  assert.deepEqual(JSON.parse(requests[0].request.body), {
    detection_hash: 'sb1:hash',
    proposal_job_id: 'job-1',
    accepted_proposals: ['p3', 'p6']
  });
  assert.deepEqual(JSON.parse(requests[1].request.body), {
    detection_hash: 'sb1:hash'
  });
  // The accepted ids are part of the request: another selection is another request.
  const attempt = new ApiMutationAttempt();
  await sceneBreakApi.apply('project', 'sb1:hash', attempt, {
    jobId: 'job-1',
    segmentIds: ['p3']
  });
  await sceneBreakApi.apply('project', 'sb1:hash', attempt, {
    jobId: 'job-1',
    segmentIds: ['p3']
  });
  await sceneBreakApi.apply('project', 'sb1:hash', attempt, {
    jobId: 'job-1',
    segmentIds: ['p3', 'p6']
  });
  const keys = requests
    .slice(2)
    .map(({ request }) => request.headers.get('Idempotency-Key'));
  assert.equal(keys[0], keys[1]);
  assert.notEqual(keys[1], keys[2]);
});

test('propose posts the optional range with an idempotency key', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, request) => {
    requests.push({ url: String(url), request });
    return Response.json(
      { job_id: 'job-1', status: 'queued' },
      { status: 202 }
    );
  });
  const queued = await sceneBreakApi.propose('project one', {
    firstChapter: 1,
    lastChapter: 6
  });
  assert.deepEqual(queued, { job_id: 'job-1', status: 'queued' });
  await sceneBreakApi.propose('project one');
  const attempt = new ApiMutationAttempt();
  await sceneBreakApi.propose('project one', { firstChapter: 2 }, attempt);
  await sceneBreakApi.propose('project one', { firstChapter: 2 }, attempt);
  for (const { url, request } of requests) {
    assert.equal(request.method, 'POST');
    assert.ok(url.endsWith('/sessions/project%20one/scene-breaks/proposals'));
  }
  assert.deepEqual(JSON.parse(requests[0].request.body), {
    first_chapter: 1,
    last_chapter: 6
  });
  assert.deepEqual(JSON.parse(requests[1].request.body), {});
  assert.deepEqual(JSON.parse(requests[2].request.body), {
    first_chapter: 2
  });
  const keys = requests.map(({ request }) =>
    request.headers.get('Idempotency-Key')
  );
  assert.ok(keys.every(Boolean));
  assert.notEqual(keys[0], keys[1]);
  // A retry of the same attempt replays; a new attempt is a new request.
  assert.equal(keys[2], keys[3]);
});
