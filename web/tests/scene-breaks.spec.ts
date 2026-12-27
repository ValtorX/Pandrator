import { expect, test, type Page } from '@playwright/test';

test.beforeEach(async ({ page }) => {
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.locator('.app-shell')).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
});

type Block = { id: string; ordinal: number; text: string };

async function createPlan(page: Page) {
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const headers = { 'X-CSRF-Token': auth.csrf_token };
  const created = await page.request.post('/api/v1/sessions', {
    headers,
    data: {
      interface_mode: 'advanced',
      name: `Scene breaks ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(created.ok()).toBeTruthy();
  const id: string = (await created.json()).id;
  const prepared = await page.request.post(
    `/api/v1/sessions/${id}/generation-plan`,
    {
      headers,
      data: {
        segments: [
          { text: 'Saturday Afternoon — Anna.' },
          { text: 'He left the library.' },
          { text: 'Monday morning — The harbour.' },
          { text: 'She ate in silence.' }
        ]
      }
    }
  );
  expect(prepared.ok()).toBeTruthy();
  const listed = await (
    await page.request.get(`/api/v1/sessions/${id}/generation-segments`)
  ).json();
  const blocks: Block[] = listed.items.map(
    (item: Block & Record<string, unknown>) => ({
      id: item.id,
      ordinal: item.ordinal,
      text: item.text
    })
  );
  return { id, blocks, planRevisionId: listed.plan_revision_id as string };
}

/** The flags the preview gives each heading and break item. */
const unmarked = { cleared: false, manual_pause_overrides: false };

function previewFor(
  sessionId: string,
  planRevisionId: string,
  blocks: Block[],
  detectionHash: string
) {
  const at = (index: number) => ({
    segment_id: blocks[index].id,
    ordinal: blocks[index].ordinal,
    text: blocks[index].text
  });
  return {
    session_id: sessionId,
    plan_revision_id: planRevisionId,
    detection_hash: detectionHash,
    counts: {
      headings: 2,
      breaks: 1,
      separators: 0,
      skipped: 1,
      marks: 3,
      already_marked: 0,
      to_mark: 3,
      proposals: 0,
      proposals_acceptable: 0,
      cleared: 0,
      manual_pause_overrides: 0,
      unmatched_headings: 0
    },
    headings: [
      { ...at(0), ...unmarked, already_marked: false },
      { ...at(2), ...unmarked, already_marked: false }
    ],
    breaks: [
      {
        ...at(1),
        ...unmarked,
        already_marked: false,
        opening_segment_id: blocks[2].id,
        opening_ordinal: blocks[2].ordinal,
        opening_kind: 'heading'
      }
    ],
    separators: [],
    skipped: [{ ...at(0), opening_kind: 'heading', reason: 'first_block' }],
    unmatched_headings: [],
    proposals: [],
    proposal_set: noProposals
  };
}

const noProposals = {
  job_id: null,
  status: 'none',
  message: 'No scene-break proposals have been asked for yet.',
  model: null,
  plan_revision_id: null,
  first_chapter: null,
  last_chapter: null,
  chapter_count: null
};

/** The preview after a proposal request succeeded: one acceptable proposal, one not. */
function proposedFor(
  sessionId: string,
  planRevisionId: string,
  blocks: Block[],
  detectionHash: string,
  jobId = 'job-propose-1'
) {
  const preview = previewFor(sessionId, planRevisionId, blocks, detectionHash);
  const at = (index: number) => ({
    segment_id: blocks[index].id,
    ordinal: blocks[index].ordinal,
    text: blocks[index].text
  });
  return {
    ...preview,
    counts: { ...preview.counts, proposals: 2, proposals_acceptable: 1 },
    proposals: [
      {
        ...at(1),
        reason: 'The scene moves to the library.',
        break_block: {
          ...at(0),
          already_marked: false,
          cleared: false,
          manual_pause_overrides: false
        },
        skipped: 'break_already_marked',
        acceptable: false
      },
      {
        ...at(3),
        reason: 'A new evening begins.',
        break_block: {
          ...at(2),
          already_marked: false,
          cleared: false,
          manual_pause_overrides: false
        },
        skipped: null,
        acceptable: true
      }
    ],
    proposal_set: {
      job_id: jobId,
      status: 'succeeded',
      message: '2 proposed openings, 1 acceptable.',
      model: 'local/test',
      plan_revision_id: planRevisionId,
      first_chapter: 1,
      last_chapter: 1,
      chapter_count: 1
    }
  };
}

async function openDrawer(page: Page, id: string) {
  await page.goto(`/sessions/${id}/generation`);
  const drawer = page.locator('[data-generation-layout]');
  const coldHydrationTimeout = process.platform === 'win32' ? 35_000 : 20_000;
  await expect(drawer).toBeVisible({ timeout: coldHydrationTimeout });
  await expect(drawer.locator('tr[data-segment-id]').first()).toBeVisible();
  return drawer;
}

async function openDialog(page: Page, drawer: ReturnType<Page['locator']>) {
  await drawer
    .getByRole('button', { name: 'Speech plans', exact: true })
    .click();
  // The menu's review status loads each time it opens and then grows the
  // menu, which moves this item; click it only once the status has settled.
  await expect(page.getByTestId('drawer-plan-review')).toHaveAttribute(
    'aria-busy',
    'false'
  );
  await page.getByRole('button', { name: 'Mark scene breaks…' }).click();
  const dialog = page.getByRole('dialog', { name: 'Mark scene breaks' });
  await expect(dialog).toBeVisible();
  return dialog;
}

test('the dialog lists the preview and applies it with the detection hash', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  const applied: { body: unknown; key: string | undefined }[] = [];
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) =>
    route.fulfill({
      json: previewFor(id, planRevisionId, blocks, 'sb1:first')
    })
  );
  await page.route(
    `**/api/v1/sessions/${id}/scene-breaks/apply`,
    async (route) => {
      applied.push({
        body: route.request().postDataJSON(),
        key: route.request().headers()['idempotency-key']
      });
      await route.fulfill({
        json: {
          session_id: id,
          plan_revision_id: planRevisionId,
          detection_hash: 'sb1:first',
          written_count: 3,
          already_set_count: 0,
          skipped_count: 0,
          marks: []
        }
      });
    }
  );
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  await expect(dialog.getByTestId('scene-break-summary')).toContainText(
    '2 headings, 1 break block, 0 separator rows, 1 skipped'
  );
  const openings = dialog.getByTestId('scene-break-opening');
  await expect(openings).toHaveCount(2);
  await expect(openings.nth(0)).toContainText('Saturday Afternoon — Anna.');
  await expect(openings.nth(0)).toContainText('First block of the book');
  await expect(openings.nth(1)).toContainText('Monday morning — The harbour.');
  await expect(openings.nth(1)).toContainText(
    'Break after segment 2: “He left the library.”'
  );
  expect(applied).toEqual([]);
  const apply = dialog.getByRole('button', { name: 'Mark 3 scene marks' });
  await apply.click();
  await expect(dialog.getByTestId('scene-break-result')).toContainText(
    'Marked 3 scene marks; 0 were already set.'
  );
  expect(applied).toHaveLength(1);
  expect(applied[0].body).toEqual({ detection_hash: 'sb1:first' });
  expect(applied[0].key).toBeTruthy();
  await expect(apply).toBeDisabled();
  await dialog.getByRole('button', { name: 'Close' }).click();
  await expect(dialog).toHaveCount(0);
});

test('an opening with a cleared mark starts unticked and an apply leaves it alone', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  const applied: unknown[] = [];
  const base = previewFor(id, planRevisionId, blocks, 'sb1:cleared');
  const cleared = {
    ...base,
    counts: {
      ...base.counts,
      cleared: 2,
      manual_pause_overrides: 1,
      unmatched_headings: 1
    },
    headings: [
      base.headings[0],
      { ...base.headings[1], cleared: true, manual_pause_overrides: true }
    ],
    breaks: [{ ...base.breaks[0], cleared: true }],
    unmatched_headings: [
      {
        segment_id: blocks[3].id,
        ordinal: blocks[3].ordinal,
        text: blocks[3].text
      }
    ]
  };
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) =>
    route.fulfill({ json: cleared })
  );
  await page.route(
    `**/api/v1/sessions/${id}/scene-breaks/apply`,
    async (route) => {
      applied.push(route.request().postDataJSON());
      await route.fulfill({
        json: {
          session_id: id,
          plan_revision_id: planRevisionId,
          detection_hash: 'sb1:cleared',
          written_count: 1,
          already_set_count: 0,
          skipped_count: 2,
          marks: [
            {
              segment_id: blocks[2].id,
              ordinal: blocks[2].ordinal,
              mark: 'scene_heading',
              status: 'skipped',
              source: 'rule'
            },
            {
              segment_id: blocks[1].id,
              ordinal: blocks[1].ordinal,
              mark: 'scene_break_after',
              status: 'skipped',
              source: 'rule'
            }
          ]
        }
      });
    }
  );
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  const notes = dialog.getByTestId('scene-break-note');
  await expect(notes).toHaveCount(3);
  await expect(notes.nth(0)).toContainText('2 marks cleared earlier');
  await expect(notes.nth(1)).toContainText('manual pause');
  await expect(notes.nth(2)).toContainText('heading mark that this list does');
  const checks = dialog.getByTestId('scene-break-opening-check');
  await expect(checks.nth(0)).toBeChecked();
  await expect(checks.nth(1)).not.toBeChecked();
  await expect(dialog.getByTestId('scene-break-opening').nth(1)).toContainText(
    'mark cleared earlier, unticked'
  );
  await expect(
    dialog.getByRole('button', { name: 'Mark 1 scene mark' })
  ).toBeVisible();
  await dialog.getByRole('button', { name: 'Mark 1 scene mark' }).click();
  expect(applied).toEqual([
    { detection_hash: 'sb1:cleared', skip_openings: [blocks[2].id] }
  ]);
  await expect(dialog.getByTestId('scene-break-result')).toContainText(
    'left unchanged because you unticked'
  );
  await expect(dialog.getByTestId('scene-break-skipped')).toHaveCount(2);
});

test('ticking and unticking openings changes what an apply leaves alone', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  const applied: unknown[] = [];
  const base = previewFor(id, planRevisionId, blocks, 'sb1:toggled');
  const cleared = {
    ...base,
    counts: { ...base.counts, cleared: 2 },
    headings: [base.headings[0], { ...base.headings[1], cleared: true }],
    breaks: [{ ...base.breaks[0], cleared: true }]
  };
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) =>
    route.fulfill({ json: cleared })
  );
  await page.route(
    `**/api/v1/sessions/${id}/scene-breaks/apply`,
    async (route) => {
      applied.push(route.request().postDataJSON());
      await route.fulfill({
        json: {
          session_id: id,
          plan_revision_id: planRevisionId,
          detection_hash: 'sb1:toggled',
          written_count: 2,
          already_set_count: 0,
          skipped_count: 1,
          marks: []
        }
      });
    }
  );
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  const checks = dialog.getByTestId('scene-break-opening-check');
  // Tick the cleared opening back on: both its marks count again.
  await checks.nth(1).check();
  await expect(
    dialog.getByRole('button', { name: 'Mark 3 scene marks' })
  ).toBeVisible();
  // Untick the first opening: its heading mark is left alone.
  await checks.nth(0).uncheck();
  await dialog.getByRole('button', { name: 'Mark 2 scene marks' }).click();
  expect(applied).toEqual([
    { detection_hash: 'sb1:toggled', skip_openings: [blocks[0].id] }
  ]);
});

test('a stale preview offers Preview again and applies the new hash', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  let previews = 0;
  const hashes: string[] = [];
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) => {
    previews += 1;
    return route.fulfill({
      json: previewFor(id, planRevisionId, blocks, `sb1:preview-${previews}`)
    });
  });
  await page.route(
    `**/api/v1/sessions/${id}/scene-breaks/apply`,
    async (route) => {
      const hash = route.request().postDataJSON().detection_hash as string;
      hashes.push(hash);
      if (hash === 'sb1:preview-1')
        return route.fulfill({
          status: 409,
          json: {
            error: {
              code: 'scene_breaks_changed',
              message:
                'The speech plan changed since the preview. Preview the scene breaks again.'
            }
          }
        });
      await route.fulfill({
        json: {
          session_id: id,
          plan_revision_id: planRevisionId,
          detection_hash: hash,
          written_count: 3,
          already_set_count: 0,
          skipped_count: 0,
          marks: []
        }
      });
    }
  );
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  await dialog.getByRole('button', { name: 'Mark 3 scene marks' }).click();
  await expect(dialog.getByRole('alert')).toContainText(
    'Preview the scene breaks again.'
  );
  await expect(
    dialog.getByRole('button', { name: 'Mark 3 scene marks' })
  ).toBeDisabled();
  await dialog.getByRole('button', { name: 'Preview again' }).click();
  await expect(dialog.getByRole('alert')).toHaveCount(0);
  expect(previews).toBe(2);
  await dialog.getByRole('button', { name: 'Mark 3 scene marks' }).click();
  await expect(dialog.getByTestId('scene-break-result')).toBeVisible();
  expect(hashes).toEqual(['sb1:preview-1', 'sb1:preview-2']);
});

test('a project without a plan names its remedy and a finished book has nothing to mark', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  let missing = true;
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) => {
    if (missing)
      return route.fulfill({
        status: 404,
        json: {
          error: {
            code: 'not_found',
            message:
              'This project has no speech plan to mark scene breaks in. Prepare the narration (Segment narration) first, then preview the scene breaks again.'
          }
        }
      });
    const done = previewFor(id, planRevisionId, blocks, 'sb1:done');
    return route.fulfill({
      json: {
        ...done,
        counts: { ...done.counts, already_marked: 3, to_mark: 0 }
      }
    });
  });
  const drawer = await openDrawer(page, id);
  let dialog = await openDialog(page, drawer);
  await expect(dialog.getByRole('alert')).toContainText(
    'Prepare the narration'
  );
  await expect(
    dialog.getByRole('button', { name: /^Mark \d+ scene marks?$/ })
  ).toBeDisabled();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  missing = false;
  dialog = await openDialog(page, drawer);
  await expect(dialog.getByTestId('scene-break-nothing')).toContainText(
    'nothing left to mark'
  );
  await expect(
    dialog.getByRole('button', { name: /^Mark \d+ scene marks?$/ })
  ).toBeDisabled();
});

test('Mark scene breaks is unavailable off the active plan', async ({
  page
}) => {
  const { id } = await createPlan(page);
  await page.route(
    `**/api/v1/sessions/${id}/generation-segments?*`,
    async (route) => {
      const response = await route.fetch();
      const payload = await response.json();
      await route.fulfill({
        response,
        json: {
          ...payload,
          is_active_revision: false,
          active_plan_revision_id: 'another-active-plan'
        }
      });
    }
  );
  const drawer = await openDrawer(page, id);
  await drawer
    .getByRole('button', { name: 'Speech plans', exact: true })
    .click();
  const item = page.getByRole('button', { name: 'Mark scene breaks…' });
  await expect(item).toBeDisabled();
  await expect(item).toHaveAttribute('title', /Available on the active plan/);
});

test('Mark scene breaks is unavailable while a run is running', async ({
  page
}) => {
  const { id, planRevisionId } = await createPlan(page);
  await page.route(`**/api/v1/sessions/${id}/generation-runs*`, (route) =>
    route.request().method() === 'GET'
      ? route.fulfill({
          json: {
            items: [
              {
                id: 'running-run',
                session_id: id,
                sequence_number: 1,
                label: 'Running',
                status: 'running',
                operation: 'generate',
                plan_revision_id: planRevisionId,
                progress: 0.2,
                settings_snapshot: {}
              }
            ]
          }
        })
      : route.fallback()
  );
  const drawer = await openDrawer(page, id);
  await drawer
    .getByRole('button', { name: 'Speech plans', exact: true })
    .click();
  const item = page.getByRole('button', { name: 'Mark scene breaks…' });
  await expect(item).toBeDisabled();
  await expect(item).toHaveAttribute('title', /no run selected or running/);
});

test('openings that need no mark, or none found, say so', async ({ page }) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  const empty = {
    session_id: id,
    plan_revision_id: planRevisionId,
    detection_hash: 'sb1:none',
    counts: {
      headings: 0,
      breaks: 0,
      separators: 0,
      skipped: 0,
      marks: 0,
      already_marked: 0,
      to_mark: 0,
      proposals: 0,
      proposals_acceptable: 0,
      cleared: 0,
      manual_pause_overrides: 0,
      unmatched_headings: 0
    },
    headings: [],
    breaks: [],
    separators: [],
    skipped: [],
    unmatched_headings: [],
    proposals: [],
    proposal_set: noProposals
  };
  const separator = {
    segment_id: blocks[0].id,
    ordinal: blocks[0].ordinal,
    text: '* * *'
  };
  let found = true;
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) =>
    route.fulfill({
      json: found
        ? {
            ...empty,
            counts: { ...empty.counts, separators: 1, skipped: 1 },
            separators: [separator],
            skipped: [
              {
                ...separator,
                opening_kind: 'separator',
                reason: 'first_block'
              }
            ]
          }
        : empty
    })
  );
  const drawer = await openDrawer(page, id);
  let dialog = await openDialog(page, drawer);
  await expect(dialog.getByTestId('scene-break-nothing')).toContainText(
    'Openings were found, but none needs a break mark'
  );
  await expect(dialog.getByTestId('scene-break-opening')).toContainText(
    'First block of the book'
  );
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  found = false;
  dialog = await openDialog(page, drawer);
  await expect(dialog.getByTestId('scene-break-nothing')).toContainText(
    'No scene breaks were found'
  );
  await expect(dialog.getByTestId('scene-break-opening')).toHaveCount(0);
});

test('an apply refused with a server error shows its message and Preview again', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) =>
    route.fulfill({
      json: previewFor(id, planRevisionId, blocks, 'sb1:first')
    })
  );
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/apply`, (route) =>
    route.fulfill({
      status: 500,
      json: {
        error: {
          code: 'internal_error',
          message: 'The scene breaks could not be marked. Try again.'
        }
      }
    })
  );
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  await dialog.getByRole('button', { name: 'Mark 3 scene marks' }).click();
  await expect(dialog.getByRole('alert')).toContainText(
    'The scene breaks could not be marked. Try again.'
  );
  await expect(
    dialog.getByRole('button', { name: 'Preview again' })
  ).toBeVisible();
});

test('applying through the real backend marks the rows and shows their badges', async ({
  page
}) => {
  const { id, blocks } = await createPlan(page);
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  // Nothing is stubbed: the backend detects the two headings, the break block
  // before the second one, and skips the book's first block.
  await expect(dialog.getByTestId('scene-break-summary')).toContainText(
    '2 headings, 1 break block, 0 separator rows, 1 skipped'
  );
  await dialog.getByRole('button', { name: 'Mark 3 scene marks' }).click();
  await expect(dialog.getByTestId('scene-break-result')).toContainText(
    'Marked 3 scene marks; 0 were already set.'
  );
  await dialog.getByRole('button', { name: 'Close' }).click();
  const badges = (index: number) =>
    drawer
      .locator(`tr[data-segment-id="${blocks[index].id}"]`)
      .getByTestId('scene-mark-badges');
  await expect(badges(0)).toHaveText('Scene heading');
  await expect(badges(1)).toHaveText('Scene break after');
  await expect(badges(2)).toHaveText('Scene heading');
  await expect(badges(3)).toHaveCount(0);
});

test('a row sets and clears one mark with its revision and shows a badge', async ({
  page
}) => {
  const { id, blocks } = await createPlan(page);
  const patches: { body: unknown; ifMatch: string | undefined }[] = [];
  const log: string[] = [];
  let refuse: { status: number; code: string; message: string } | null = null;
  page.on('request', (request) => {
    if (request.url().includes(`/sessions/${id}/output-assemblies/latest`))
      log.push('assembly');
  });
  await page.route(
    `**/api/v1/generation-segments/${blocks[1].id}*`,
    async (route) => {
      if (route.request().method() !== 'PATCH') return route.fallback();
      log.push('patch');
      patches.push({
        body: route.request().postDataJSON(),
        ifMatch: route.request().headers()['if-match']
      });
      if (refuse)
        return route.fulfill({
          status: refuse.status,
          json: { error: { code: refuse.code, message: refuse.message } }
        });
      await route.continue();
    }
  );
  const drawer = await openDrawer(page, id);
  const row = drawer.locator(`tr[data-segment-id="${blocks[1].id}"]`);
  await row.getByRole('button', { name: 'Options for segment 2' }).click();
  const breakBox = page.getByRole('checkbox', {
    name: 'Scene break after for segment 2'
  });
  await expect(breakBox).not.toBeChecked();
  await breakBox.check();
  await expect(row.getByTestId('scene-mark-badges')).toContainText(
    'Scene break'
  );
  expect(patches).toHaveLength(1);
  expect(patches[0].body).toEqual({ scene_break_after: true });
  expect(patches[0].ifMatch).toMatch(/^"\d+"$/);
  await expect(breakBox).toBeChecked();

  // The clear sends only that mark, then the playlist (assembly) is read again.
  const before = log.length;
  await breakBox.uncheck();
  await expect(row.getByTestId('scene-mark-badges')).toHaveCount(0);
  expect(patches).toHaveLength(2);
  expect(patches[1].body).toEqual({ scene_break_after: false });
  expect(patches[1].ifMatch).toMatch(/^"\d+"$/);
  const revision = (match: string | undefined) =>
    Number(match?.replaceAll('"', ''));
  expect(revision(patches[1].ifMatch)).toBeGreaterThan(
    revision(patches[0].ifMatch)
  );
  await expect
    .poll(() => log.slice(before).join(','))
    .toMatch(/^patch,(.*,)?assembly/);

  // A refused edit shows the server's message and the row keeps its mark.
  // Wait for the mark to be saved (badge back, third PATCH sent) before
  // refusing, so the refusal cannot catch this PATCH instead.
  await breakBox.check();
  await expect(row.getByTestId('scene-mark-badges')).toContainText(
    'Scene break'
  );
  expect(patches).toHaveLength(3);
  await expect(breakBox).toBeChecked();
  for (const refusal of [
    {
      status: 409,
      code: 'revision_conflict',
      message: 'The segment changed. Reload it and try again.'
    },
    {
      status: 422,
      code: 'validation_error',
      message: 'A scene mark cannot be combined with text. Send it on its own.'
    }
  ]) {
    refuse = refusal;
    // A plain click: the refusal can tick the box again before uncheck()
    // reads it, which uncheck() reports as a click that changed nothing.
    const sent = patches.length;
    await breakBox.click();
    await expect.poll(() => patches.length).toBe(sent + 1);
    await expect(page.getByText(refusal.message)).toBeVisible();
    await expect(breakBox).toBeChecked();
    expect(patches[patches.length - 1].body).toEqual({
      scene_break_after: false
    });
  }
});

async function routeJob(page: Page, jobId: string, statuses: string[]) {
  let polls = 0;
  await page.route(`**/api/v1/jobs/${jobId}`, (route) => {
    const status = statuses[Math.min(polls, statuses.length - 1)];
    polls += 1;
    return route.fulfill({
      json: {
        id: jobId,
        kind: 'scene_breaks.propose',
        status,
        progress: status === 'succeeded' ? 1 : 0.4,
        progress_detail:
          status === 'succeeded'
            ? 'Found 2 proposed scene openings; nothing was marked'
            : 'Read 0 of 1 batches of rows'
      }
    });
  });
}

test('Suggest breaks waits for the job, lists proposals unticked and marks only the ticked ones', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  const proposed: { body: unknown; key: string | undefined }[] = [];
  const applied: { body: unknown }[] = [];
  let asked = false;
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) =>
    route.fulfill({
      json: asked
        ? proposedFor(id, planRevisionId, blocks, 'sb1:first')
        : previewFor(id, planRevisionId, blocks, 'sb1:first')
    })
  );
  await page.route(
    `**/api/v1/sessions/${id}/scene-breaks/proposals`,
    async (route) => {
      proposed.push({
        body: route.request().postDataJSON(),
        key: route.request().headers()['idempotency-key']
      });
      asked = true;
      await route.fulfill({
        status: 202,
        json: { job_id: 'job-propose-1', status: 'queued' }
      });
    }
  );
  await routeJob(page, 'job-propose-1', ['queued', 'running', 'succeeded']);
  await page.route(
    `**/api/v1/sessions/${id}/scene-breaks/apply`,
    async (route) => {
      applied.push({ body: route.request().postDataJSON() });
      await route.fulfill({
        json: {
          session_id: id,
          plan_revision_id: planRevisionId,
          detection_hash: 'sb1:first',
          written_count: 4,
          already_set_count: 0,
          skipped_count: 0,
          marks: []
        }
      });
    }
  );
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  await expect(dialog.getByTestId('scene-break-suggest')).toContainText(
    'may cost'
  );
  await expect(dialog.getByTestId('scene-break-proposal')).toHaveCount(0);
  await dialog.getByTestId('scene-break-first-chapter').fill('1');
  await dialog.getByTestId('scene-break-last-chapter').fill('6');
  await dialog.getByRole('button', { name: 'Suggest breaks' }).click();
  await expect(dialog.getByTestId('scene-break-suggest-status')).toContainText(
    'Read 0 of 1 batches of rows'
  );
  const proposals = dialog.getByTestId('scene-break-proposal');
  await expect(proposals).toHaveCount(2, { timeout: 15_000 });
  expect(proposed).toHaveLength(1);
  expect(proposed[0].body).toEqual({ first_chapter: 1, last_chapter: 6 });
  expect(proposed[0].key).toBeTruthy();
  await expect(dialog.getByTestId('scene-break-proposal-status')).toContainText(
    '2 proposed openings, 1 acceptable. Model: local/test.'
  );
  await expect(proposals.nth(0)).toContainText('He left the library.');
  await expect(proposals.nth(0)).toContainText(
    'The scene moves to the library.'
  );
  await expect(proposals.nth(0)).toContainText('Cannot be accepted');
  await expect(proposals.nth(0).getByRole('checkbox')).toBeDisabled();
  await expect(proposals.nth(1)).toContainText('She ate in silence.');
  await expect(proposals.nth(1)).toContainText('A new evening begins.');
  await expect(
    proposals.nth(1).getByTestId('scene-break-proposal-block-text')
  ).toHaveText('Monday morning — The harbour.');
  // Unticked by default: the button counts the rule's marks only.
  const box = proposals.nth(1).getByRole('checkbox');
  await expect(box).not.toBeChecked();
  await expect(
    dialog.getByRole('button', { name: 'Mark 3 scene marks' })
  ).toBeEnabled();
  await box.check();
  const apply = dialog.getByRole('button', { name: 'Mark 4 scene marks' });
  await apply.click();
  await expect(dialog.getByTestId('scene-break-result')).toContainText(
    'Marked 4 scene marks'
  );
  expect(applied).toEqual([
    {
      body: {
        detection_hash: 'sb1:first',
        proposal_job_id: 'job-propose-1',
        accepted_proposals: [blocks[3].id]
      }
    }
  ]);
});

test('an untouched proposal list applies the rule marks alone, and a book with only proposals can mark one', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  const applied: unknown[] = [];
  const base = proposedFor(id, planRevisionId, blocks, 'sb1:done');
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) =>
    route.fulfill({ json: base })
  );
  await page.route(
    `**/api/v1/sessions/${id}/scene-breaks/apply`,
    async (route) => {
      applied.push(route.request().postDataJSON());
      await route.fulfill({
        json: {
          session_id: id,
          plan_revision_id: planRevisionId,
          detection_hash: 'sb1:done',
          written_count: 3,
          already_set_count: 0,
          skipped_count: 0,
          marks: []
        }
      });
    }
  );
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  await dialog.getByRole('button', { name: 'Mark 3 scene marks' }).click();
  await expect(dialog.getByTestId('scene-break-result')).toBeVisible();
  // No proposal was ticked, so none is named: the request is the rule's alone.
  expect(applied).toEqual([{ detection_hash: 'sb1:done' }]);
  await dialog.getByRole('button', { name: 'Close' }).click();

  // Every rule mark already set: only a ticked proposal can be marked.
  await page.unroute(`**/api/v1/sessions/${id}/scene-breaks/preview`);
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) =>
    route.fulfill({
      json: {
        ...base,
        counts: { ...base.counts, already_marked: 3, to_mark: 0 }
      }
    })
  );
  const again = await openDialog(page, drawer);
  await expect(again.getByTestId('scene-break-nothing')).toContainText(
    'Tick a proposed break below to mark it.'
  );
  await expect(
    again.getByRole('button', { name: 'Mark 0 scene marks' })
  ).toBeDisabled();
  await again
    .getByTestId('scene-break-proposal')
    .nth(1)
    .getByRole('checkbox')
    .check();
  await expect(again.getByTestId('scene-break-nothing')).toHaveCount(0);
  await again.getByRole('button', { name: 'Mark 1 scene mark' }).click();
  await expect(again.getByTestId('scene-break-result')).toBeVisible();
  expect(applied[1]).toEqual({
    detection_hash: 'sb1:done',
    proposal_job_id: 'job-propose-1',
    accepted_proposals: [blocks[3].id]
  });
});

test('asking without a provider, while one runs, or with a stale list names the remedy', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  let previews = 0;
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) => {
    previews += 1;
    return route.fulfill({
      json: proposedFor(id, planRevisionId, blocks, `sb1:preview-${previews}`)
    });
  });
  let refusal: { status: number; code: string; message: string } = {
    status: 422,
    code: 'llm_provider_required',
    message:
      'No enabled LLM provider with a default model is configured. Configure an enabled LLM provider and default model under Providers, then ask for scene-break proposals again.'
  };
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/proposals`, (route) =>
    route.fulfill({
      status: refusal.status,
      json: { error: { code: refusal.code, message: refusal.message } }
    })
  );
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/apply`, (route) =>
    route.fulfill({
      status: 409,
      json: {
        error: {
          code: 'scene_break_proposals_changed',
          message:
            'An accepted proposal is not a current, acceptable proposal. Preview the scene breaks again.'
        }
      }
    })
  );
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  const suggest = dialog.getByRole('button', { name: 'Suggest breaks' });
  await suggest.click();
  const failure = dialog.getByTestId('scene-break-suggest-failure');
  await expect(failure).toContainText('default model under Providers');
  await expect(failure).toHaveAttribute(
    'data-failure-kind',
    'provider_required'
  );
  await expect(suggest).toBeEnabled();

  refusal = {
    status: 409,
    code: 'scene_break_proposals_running',
    message:
      'A scene-break proposal request is already running (job job-9). Wait for it to finish (or cancel it), then preview.'
  };
  await suggest.click();
  await expect(failure).toContainText('already running (job job-9)');
  await expect(failure).toHaveAttribute('data-failure-kind', 'running');
  const before = previews;
  await dialog.getByRole('button', { name: 'Preview again' }).click();
  await expect(failure).toHaveCount(0);
  expect(previews).toBe(before + 1);

  // An accepted proposal that is no longer current refuses the apply.
  await dialog
    .getByTestId('scene-break-proposal')
    .nth(1)
    .getByRole('checkbox')
    .check();
  await dialog.getByRole('button', { name: 'Mark 4 scene marks' }).click();
  await expect(dialog.getByRole('alert')).toContainText(
    'Preview the scene breaks again.'
  );
  await expect(
    dialog.getByRole('button', { name: 'Mark 4 scene marks' })
  ).toBeDisabled();
  await dialog.getByRole('button', { name: 'Preview again' }).click();
  await expect(dialog.getByRole('alert')).toHaveCount(0);

  // A range the book cannot have is caught before anything is asked.
  await dialog.getByTestId('scene-break-first-chapter').fill('4');
  await dialog.getByTestId('scene-break-last-chapter').fill('2');
  await suggest.click();
  await expect(failure).toContainText('must not come after');
});

test('a failed, cancelled or stale request says so and lists no proposals', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  const states = [
    {
      status: 'failed',
      message:
        'The last proposal request failed: The model replied unusably twice. Ask again, or pick another default model under Providers.'
    },
    {
      status: 'canceled',
      message:
        'The last proposal request was cancelled, so there are no proposals. Ask again.'
    },
    {
      status: 'stale',
      message:
        'The last proposal request was made on an earlier speech plan revision, so its proposals no longer apply. Ask again.'
    }
  ];
  let index = 0;
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) => {
    const state = states[index];
    return route.fulfill({
      json: {
        ...previewFor(id, planRevisionId, blocks, 'sb1:first'),
        proposal_set: { ...noProposals, job_id: 'job-propose-1', ...state }
      }
    });
  });
  const drawer = await openDrawer(page, id);
  for (index = 0; index < states.length; index += 1) {
    const dialog = await openDialog(page, drawer);
    const status = dialog.getByTestId('scene-break-proposal-status');
    await expect(status).toContainText(states[index].message);
    await expect(status).toHaveAttribute(
      'data-proposal-status',
      states[index].status
    );
    await expect(dialog.getByTestId('scene-break-proposal')).toHaveCount(0);
    await dialog.getByRole('button', { name: 'Cancel' }).click();
  }
});

test('reopening the dialog while a request runs follows it again, and Cancel stops it', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  let cancelRequests = 0;
  let polls = 0;
  const jobStatus = () =>
    cancelRequests === 0
      ? 'running'
      : polls++ === 0
        ? 'cancel_requested'
        : 'canceled';
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) => {
    const canceled = cancelRequests > 0 && polls > 1;
    return route.fulfill({
      json: {
        ...previewFor(id, planRevisionId, blocks, 'sb1:first'),
        proposal_set: {
          ...noProposals,
          job_id: 'job-propose-2',
          status: canceled ? 'canceled' : 'running',
          message: canceled
            ? 'The last proposal request was cancelled, so there are no proposals. Ask again.'
            : 'The proposal request is being made (job job-propose-2). Preview again when the request has finished, or cancel it.'
        }
      }
    });
  });
  await page.route('**/api/v1/jobs/job-propose-2', (route) => {
    const status = jobStatus();
    return route.fulfill({
      json: {
        id: 'job-propose-2',
        kind: 'scene_breaks.propose',
        status,
        progress: 0.4,
        progress_detail: 'Read 0 of 1 batches of rows'
      }
    });
  });
  await page.route('**/api/v1/jobs/job-propose-2/cancel', (route) => {
    cancelRequests += 1;
    return route.fulfill({
      json: {
        id: 'job-propose-2',
        kind: 'scene_breaks.propose',
        status: 'cancel_requested'
      }
    });
  });
  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  // The request was already running when the dialog opened: it is followed, with Cancel.
  const status = dialog.getByTestId('scene-break-suggest-status');
  await expect(status).toContainText('Read 0 of 1 batches of rows');
  await expect(dialog.getByTestId('scene-break-suggest-button')).toBeDisabled();
  const cancel = dialog.getByTestId('scene-break-cancel-button');
  await expect(cancel).toBeEnabled();
  await cancel.click();
  await expect(cancel).toBeDisabled();
  await expect(status).toHaveText('Cancelling the request…');
  expect(cancelRequests).toBe(1);
  // The job ends canceled: the dialog reloads and says so.
  const note = dialog.getByTestId('scene-break-proposal-status');
  await expect(note).toHaveAttribute('data-proposal-status', 'canceled', {
    timeout: 15_000
  });
  await expect(dialog.getByTestId('scene-break-cancel-button')).toHaveCount(0);
  expect(cancelRequests).toBe(1);
});

test('unticked cleared marks, already-marked checks, proposal warnings and conflict reload behave accurately', async ({
  page
}) => {
  const { id, blocks, planRevisionId } = await createPlan(page);
  const base = proposedFor(id, planRevisionId, blocks, 'sb1:edge-1');
  let reloadCount = 0;
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/preview`, (route) => {
    reloadCount += 1;
    if (reloadCount === 1) {
      // Opening 0 is already fully marked; opening 1 has cleared unset marks -> all unset unticked.
      return route.fulfill({
        json: {
          ...base,
          counts: {
            ...base.counts,
            already_marked: 1,
            to_mark: 2,
            cleared: 2
          },
          headings: [
            { ...base.headings[0], already_marked: true },
            { ...base.headings[1], already_marked: false, cleared: true }
          ],
          breaks: [{ ...base.breaks[0], already_marked: false, cleared: true }],
          proposals: [
            base.proposals[0],
            {
              ...base.proposals[1],
              break_block: {
                ...base.proposals[1].break_block,
                cleared: true,
                manual_pause_overrides: true
              }
            }
          ]
        }
      });
    }
    // Second preview (after conflict reload) shows a running proposal job and proposal becomes unacceptable.
    return route.fulfill({
      json: {
        ...base,
        proposals: [
          base.proposals[0],
          {
            ...base.proposals[1],
            acceptable: false,
            skipped: 'break_already_marked'
          }
        ],
        proposal_set: {
          ...noProposals,
          job_id: 'job-resumed',
          status: 'running',
          message: 'The proposal request is being made (job job-resumed).'
        }
      }
    });
  });
  await page.route(`**/api/v1/sessions/${id}/scene-breaks/apply`, (route) =>
    route.fulfill({
      status: 409,
      json: {
        error: {
          code: 'scene_break_proposals_changed',
          message:
            'An accepted proposal is not a current, acceptable proposal. Preview the scene breaks again.'
        }
      }
    })
  );
  await routeJob(page, 'job-resumed', ['running']);

  const drawer = await openDrawer(page, id);
  const dialog = await openDialog(page, drawer);
  // All unset rule marks are unticked (cleared earlier): banner must not claim everything is marked.
  await expect(dialog.getByTestId('scene-break-nothing')).toContainText(
    'All found scene breaks are unticked. Tick an opening to mark it.'
  );
  // Opening 0 has unsetMarks === 0, so its checkbox is disabled.
  const openingChecks = dialog.getByTestId('scene-break-opening-check');
  await expect(openingChecks.nth(0)).toBeDisabled();
  await expect(openingChecks.nth(1)).toBeEnabled();
  // Proposal break block shows cleared and manual-pause warnings.
  const proposal = dialog.getByTestId('scene-break-proposal').nth(1);
  await expect(
    proposal.getByTestId('scene-break-proposal-cleared')
  ).toContainText('mark cleared earlier');
  await expect(
    proposal.getByTestId('scene-break-proposal-manual-pause')
  ).toContainText('manual pause set, the mark has no effect');

  // Tick the proposal, hit 409 conflict, then click Preview again: ticked clears & running job resumes.
  const proposalCheck = proposal.getByRole('checkbox');
  await proposalCheck.check();
  await dialog.getByRole('button', { name: 'Mark 1 scene mark' }).click();
  await expect(dialog.getByRole('alert')).toContainText(
    'Preview the scene breaks again.'
  );
  await dialog.getByRole('button', { name: 'Preview again' }).click();
  await expect(proposalCheck).not.toBeChecked();
  await expect(proposalCheck).toBeDisabled();
  await expect(dialog.getByTestId('scene-break-suggest-status')).toContainText(
    'Read 0 of 1 batches of rows'
  );
  await expect(dialog.getByTestId('scene-break-cancel-button')).toBeVisible();
});
