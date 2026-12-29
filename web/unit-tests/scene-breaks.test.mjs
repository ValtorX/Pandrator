import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { readFileSync } from 'node:fs';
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
  clearedOpeningIds,
  proposalJobEnded,
  proposalSkipLabel,
  sceneBreakApi,
  sceneBreakFailure,
  sceneBreakNotes,
  sceneBreakOpenings,
  sceneBreakProposals,
  sceneBreakSummary,
  sceneMarkLabel,
  sceneMarkTotal,
  skipReasonLabel,
  skippedOpeningIds
} = await import(
  `data:text/javascript;base64,${Buffer.from(bundle.outputFiles[0].text).toString('base64')}`
);

const row = (segment_id, ordinal, text) => ({ segment_id, ordinal, text });
const mark = (item) => ({
  ...item,
  cleared: false,
  manual_pause_overrides: false
});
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
    proposals_acceptable: 0,
    cleared: 0,
    manual_pause_overrides: 0,
    unmatched_headings: 0
  },
  headings: [
    {
      ...mark(row('h1', 1, 'Saturday Afternoon — Anna.')),
      already_marked: false
    },
    {
      ...mark(row('h2', 5, 'Monday morning — The harbour.')),
      already_marked: true
    },
    // A heading right after the separator continues its opening: no break, no skip.
    { ...mark(row('h3', 9, 'Tuesday evening — Anna.')), already_marked: false }
  ],
  breaks: [
    {
      ...mark(row('b1', 4, 'He left the library.')),
      already_marked: true,
      opening_segment_id: 'h2',
      opening_ordinal: 5,
      opening_kind: 'heading'
    },
    {
      ...mark(row('b2', 7, 'She ate in silence.')),
      already_marked: false,
      opening_segment_id: 's1',
      opening_ordinal: 8,
      opening_kind: 'separator'
    }
  ],
  separators: [row('s1', 8, '* * *')],
  unmatched_headings: [],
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
        already_marked: false,
        cleared: false,
        manual_pause_overrides: false
      },
      skipped: 'break_already_marked',
      acceptable: false
    },
    {
      ...row('p3', 12, 'Weeks later, she left.'),
      reason: 'Time skip.',
      break_block: {
        ...row('b3', 11, 'He nodded.'),
        already_marked: false,
        cleared: true,
        manual_pause_overrides: true
      },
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
    alreadyMarked: false,
    cleared: true,
    manualPause: true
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
  assert.match(skipReasonLabel('after_scene_heading'), /heading above/);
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

/** Answers like the server, but the first answer of request `lost` never arrives. */
function answersExcept(lost, requests, answer = () => Response.json({})) {
  return async (url, request) => {
    requests.push({ url: String(url), request });
    if (requests.length === lost) throw new TypeError('connection lost');
    return answer();
  };
}

test('preview and apply post to the scene break routes and replay an unchanged apply', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', answersExcept(2, requests));
  await sceneBreakApi.preview('project one');
  const attempt = new ApiMutationAttempt();
  await assert.rejects(sceneBreakApi.apply('project one', 'sb1:hash', attempt));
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
  t.mock.method(globalThis, 'fetch', answersExcept(3, requests));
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
  await assert.rejects(
    sceneBreakApi.apply('project', 'sb1:hash', attempt, {
      jobId: 'job-1',
      segmentIds: ['p3']
    })
  );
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
  t.mock.method(
    globalThis,
    'fetch',
    answersExcept(3, requests, () =>
      Response.json({ job_id: 'job-1', status: 'queued' }, { status: 202 })
    )
  );
  const queued = await sceneBreakApi.propose('project one', {
    firstChapter: 1,
    lastChapter: 6
  });
  assert.deepEqual(queued, { job_id: 'job-1', status: 'queued' });
  await sceneBreakApi.propose('project one');
  const attempt = new ApiMutationAttempt();
  await assert.rejects(
    sceneBreakApi.propose('project one', { firstChapter: 2 }, attempt)
  );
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

const clearedPreview = {
  ...preview,
  counts: {
    ...preview.counts,
    cleared: 2,
    manual_pause_overrides: 1,
    unmatched_headings: 1
  },
  headings: preview.headings.map((item) =>
    item.segment_id === 'h1'
      ? { ...item, cleared: true, manual_pause_overrides: true }
      : item
  ),
  breaks: preview.breaks.map((item) =>
    item.segment_id === 'b2' ? { ...item, cleared: true } : item
  ),
  unmatched_headings: [row('u1', 30, 'Three days later.')]
};

test('an opening with a cleared mark starts unticked and is left out of the count', () => {
  assert.deepEqual([...clearedOpeningIds(preview)], []);
  assert.deepEqual([...clearedOpeningIds(clearedPreview)].sort(), ['h1', 's1']);
  const openings = sceneBreakOpenings(clearedPreview);
  const byId = Object.fromEntries(
    openings.map((item) => [item.segmentId, item])
  );
  assert.equal(byId.h1.cleared, true);
  assert.equal(byId.h1.manualPause, true);
  assert.equal(byId.h1.unsetMarks, 1);
  // The separator's break (b2) is its only mark; h2 has two marks, both set.
  assert.equal(byId.s1.unsetMarks, 1);
  assert.equal(byId.h2.unsetMarks, 0);
  assert.equal(byId.h2.hasMarks, true);
  // The heading that continues a run carries a heading mark to write, so it has a check.
  assert.equal(byId.h3.hasMarks, true);
  // Three marks are left to write; unticking the two cleared openings leaves h3's.
  assert.equal(sceneMarkTotal(clearedPreview, new Set(), new Set()), 3);
  assert.equal(
    sceneMarkTotal(
      clearedPreview,
      new Set(),
      clearedOpeningIds(clearedPreview)
    ),
    1
  );
  assert.deepEqual(
    skippedOpeningIds(clearedPreview, new Set(['s1', 'h1', 'nobody'])),
    ['h1', 's1']
  );
});

test('the notes name manual pauses, cleared marks and unmatched headings', () => {
  assert.deepEqual(sceneBreakNotes(preview), []);
  const notes = sceneBreakNotes(clearedPreview);
  assert.equal(notes.length, 3);
  assert.match(notes[0], /2 marks cleared earlier are unticked/);
  assert.match(notes[1], /1 listed block has a manual pause/);
  assert.match(
    notes[2],
    /1 row carries a heading mark that this list does not find/
  );
});

test('apply sends the unticked openings as skip_openings only when there are some', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, request) => {
    requests.push({ url: String(url), request });
    return Response.json({});
  });
  await sceneBreakApi.apply('project', 'sb1:hash', new ApiMutationAttempt());
  await sceneBreakApi.apply(
    'project',
    'sb1:hash',
    new ApiMutationAttempt(),
    undefined,
    ['h1']
  );
  assert.deepEqual(JSON.parse(requests[0].request.body), {
    detection_hash: 'sb1:hash'
  });
  assert.deepEqual(JSON.parse(requests[1].request.body), {
    detection_hash: 'sb1:hash',
    skip_openings: ['h1']
  });
});

test('the apply body is the shared fixture the server test posts (V4)', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, request) => {
    requests.push({ url: String(url), request });
    return Response.json({});
  });
  await sceneBreakApi.apply(
    'project',
    '{{detection_hash}}',
    new ApiMutationAttempt(),
    { jobId: '{{proposal_job_id}}', segmentIds: ['{{accepted_proposal}}'] },
    ['{{skipped_opening}}']
  );
  const fixture = JSON.parse(
    readFileSync(
      new URL(
        '../../tests/fixtures/scene-break-apply-body.json',
        import.meta.url
      ),
      'utf8'
    )
  );
  // Key order does not matter to the server; the keys and values do.
  assert.deepEqual(JSON.parse(requests[0].request.body), fixture);
});

test('a heading that continues a run is labelled as continuing the heading above', () => {
  assert.match(
    skipReasonLabel('after_scene_heading'),
    /Continues the heading above/
  );
});

test('sceneBreakOpenings includes after_scene_heading skipped-only rows in book order', () => {
  const withRun = {
    ...preview,
    skipped: [
      ...preview.skipped,
      {
        ...row('h_cont', 6, 'Monday — Bob.'),
        opening_kind: 'heading',
        reason: 'after_scene_heading'
      }
    ]
  };
  const openings = sceneBreakOpenings(withRun);
  const cont = openings.find((item) => item.segmentId === 'h_cont');
  assert.ok(cont);
  assert.deepEqual(
    openings.map((item) => item.segmentId),
    ['h1', 'h2', 'h_cont', 's1', 'h3']
  );
  assert.equal(cont.kind, 'heading');
  assert.equal(cont.skippedReason, 'after_scene_heading');
  assert.equal(cont.hasMarks, false);
  assert.equal(cont.unsetMarks, 0);
  assert.equal(cont.continues, false);
});

test('propose forwards zero chapter numbers rather than dropping them as falsy', async (t) => {
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, request) => {
    requests.push({ url: String(url), request });
    return Response.json(
      { job_id: 'job-0', status: 'queued' },
      { status: 202 }
    );
  });
  await sceneBreakApi.propose('project', { firstChapter: 0, lastChapter: 0 });
  assert.deepEqual(JSON.parse(requests[0].request.body), {
    first_chapter: 0,
    last_chapter: 0
  });
});
