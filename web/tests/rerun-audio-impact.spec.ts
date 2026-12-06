import {
  expect,
  test,
  type Locator,
  type Page,
  type Route
} from '@playwright/test';

// Run again on Segment narration: the confirmation opens at once, fills in
// the blocks a re-run would leave without audio, and starts one run however
// often Run is clicked.

async function login(page: Page) {
  page.on('pageerror', () => {});
  await page.goto('/');
  await page.getByLabel('Owner password').fill('pandrator-e2e');
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Sign out' })).toBeVisible();
  const tour = page.getByRole('button', { name: 'Close tour' });
  if (await tour.isVisible()) await tour.click();
}

async function createSession(page: Page) {
  const auth = await (await page.request.get('/api/v1/auth/status')).json();
  const response = await page.request.post('/api/v1/sessions', {
    headers: { 'X-CSRF-Token': auth.csrf_token },
    data: {
      interface_mode: 'advanced',
      name: `Run again ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(response.ok()).toBeTruthy();
  return (await response.json()).id as string;
}

const prepared = {
  id: 'prepared-1',
  session_id: null,
  kind: 'json',
  role: 'prepared_text',
  raw_role: 'prepared_text',
  path: '/fake/prepared.json',
  relative_path: 'prepared.json',
  mime_type: 'application/json',
  size_bytes: 1234,
  content_hash: 'hash-prepared',
  state: 'current',
  metadata_json: {},
  created_at: '2026-01-02T03:04:05Z',
  version: 1,
  is_selected: true,
  parent_ids: [],
  settings_hash: null
};

function mockWorkflow(page: Page, id: string) {
  return page.route(`**/api/v1/sessions/${id}/workflow`, (route) =>
    route.fulfill({
      json: {
        session_id: id,
        workflow_kind: 'audiobook',
        workflow_preset: 'default',
        revision: 1,
        sources: [],
        stages: [
          {
            number: 2,
            key: 'prepare_text',
            title: 'Segment narration',
            explanation: 'Segment narration explanation.',
            status: 'completed',
            executable: true,
            included: true,
            artifacts: [prepared],
            artifact: prepared,
            selected_artifact_id: prepared.id,
            selection_revision: 1,
            job_id: null,
            progress: null,
            detail: null,
            usage: null,
            run_metrics: null
          }
        ]
      }
    })
  );
}

const plainImpact = {
  stage_key: 'prepare_text',
  selected_artifact: null,
  dependent_selections: [],
  descendant_counts: {},
  descendant_total: 0
};

/** A response the test releases when it chooses, to hold a request in flight. */
function held() {
  let release: () => void = () => {};
  const released = new Promise<void>((resolve) => (release = resolve));
  return { release, released };
}

async function openSession(page: Page) {
  await login(page);
  const id = await createSession(page);
  await mockWorkflow(page, id);
  return id;
}

async function expandStageCard(card: Locator) {
  const toggle = card.getByTestId('stage-disclosure-toggle');
  await expect(async () => {
    if ((await toggle.getAttribute('aria-expanded')) !== 'true') {
      await toggle.click();
    }
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
  }).toPass({ timeout: 10_000 });
}

async function gotoSegmentNarration(page: Page, id: string) {
  await page.goto(`/sessions/${id}`);
  await expect(page.getByTestId('session-workflow-root')).toHaveAttribute(
    'data-initialized',
    'true',
    { timeout: 60_000 }
  );
  const card = page.locator('article').filter({
    has: page.getByRole('heading', { name: 'Segment narration', exact: true })
  });
  // A completed stage starts folded; Run again is in its details.
  await expandStageCard(card);
  return card.getByRole('button', { name: 'Run again', exact: true });
}

test('the confirmation counts the blocks a re-run would leave without audio', async ({
  page
}) => {
  const id = await openSession(page);
  const count = held();
  const impactRequests: string[] = [];
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/impact*`,
    async (route: Route) => {
      const url = new URL(route.request().url());
      impactRequests.push(url.search);
      if (url.searchParams.get('audio') !== '1')
        return route.fulfill({ json: plainImpact });
      await count.released;
      return route.fulfill({
        json: {
          ...plainImpact,
          audio_impact: {
            available: true,
            blocks: 5167,
            blocks_with_audio: 5157,
            blocks_losing_audio: 2,
            blocks_recut: 2
          }
        }
      });
    }
  );
  const runAgain = await gotoSegmentNarration(page, id);
  await runAgain.click();
  const dialog = page.getByRole('dialog', {
    name: 'Run segment narration again?'
  });
  await expect(dialog).toBeVisible();
  const line = dialog.getByTestId('rerun-audio-impact');
  await expect(line).toHaveText(
    'Counting the blocks that would lose their audio…'
  );
  // Run stays available while the count is made, and says it will not wait.
  await expect(
    dialog.getByRole('button', { name: 'Run without waiting for the count' })
  ).toBeEnabled();
  await expect(
    dialog.getByRole('button', { name: 'Run and switch when ready' })
  ).toHaveCount(0);
  count.release();
  await expect(line).toHaveText(
    'Up to 2 blocks of the 5157 with audio would be cut again and lose their audio. They need to be generated again.'
  );
  await expect(
    dialog.getByRole('button', { name: 'Run and switch when ready' })
  ).toBeEnabled();
  await expect(
    dialog.getByRole('button', { name: 'Run without waiting for the count' })
  ).toHaveCount(0);
  expect(impactRequests).toEqual(['', '?audio=1']);
});

test('Run can be confirmed while the count is still being made', async ({
  page
}) => {
  const id = await openSession(page);
  const count = held();
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/impact*`,
    async (route: Route) => {
      if (new URL(route.request().url()).searchParams.get('audio') !== '1')
        return route.fulfill({ json: plainImpact });
      await count.released;
      return route.fulfill({ json: plainImpact });
    }
  );
  const bodies: unknown[] = [];
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/run`,
    (route: Route) => {
      bodies.push(route.request().postDataJSON());
      return route.fulfill({
        status: 409,
        json: {
          error: {
            code: 'stage_already_running',
            message: 'Segment narration is already queued or running.',
            details: null,
            request_id: 'request-3'
          }
        }
      });
    }
  );
  const runAgain = await gotoSegmentNarration(page, id);
  await runAgain.click();
  const dialog = page.getByRole('dialog', {
    name: 'Run segment narration again?'
  });
  await expect(dialog.getByTestId('rerun-audio-impact')).toHaveText(
    'Counting the blocks that would lose their audio…'
  );
  const runNow = dialog.getByRole('button', {
    name: 'Run without waiting for the count'
  });
  await expect(runNow).toBeEnabled();
  await runNow.click();
  await expect(dialog).toBeHidden();
  await expect.poll(() => bodies.length).toBe(1);
  expect(bodies).toEqual([{}]);
  count.release();
});

test('a count that cannot be made says so and still allows the run', async ({
  page
}) => {
  const id = await openSession(page);
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/impact*`,
    (route: Route) =>
      route.fulfill({
        json: new URL(route.request().url()).searchParams.get('audio')
          ? {
              ...plainImpact,
              audio_impact: {
                available: false,
                reason:
                  'Stage prepare_text is missing a required input artifact',
                blocks: null,
                blocks_with_audio: null,
                blocks_losing_audio: null,
                blocks_recut: null
              }
            }
          : plainImpact
      })
  );
  const runAgain = await gotoSegmentNarration(page, id);
  await runAgain.click();
  const dialog = page.getByRole('dialog', {
    name: 'Run segment narration again?'
  });
  await expect(dialog.getByTestId('rerun-audio-impact')).toHaveText(
    'The blocks that would lose their audio could not be counted: Stage prepare_text is missing a required input artifact. You can still run it.'
  );
  await expect(
    dialog.getByRole('button', { name: 'Run and switch when ready' })
  ).toBeEnabled();
});

test('repeated clicks start one run and a refusal shows its remedy', async ({
  page
}) => {
  const id = await openSession(page);
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/impact*`,
    (route: Route) => route.fulfill({ json: plainImpact })
  );
  const reply = held();
  const runs: number[] = [];
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/run`,
    async (route: Route) => {
      runs.push(runs.length + 1);
      await reply.released;
      return route.fulfill({
        status: 409,
        json: {
          error: {
            code: 'stage_already_running',
            message:
              'Segment narration is already queued or running. Wait for it to finish, or cancel it on its stage or in Activity & logs, then run it again.',
            details: { job_id: 'job-1', stage_key: 'prepare_text' },
            request_id: 'request-1'
          }
        }
      });
    }
  );
  const runAgain = await gotoSegmentNarration(page, id);
  await runAgain.click();
  const dialog = page.getByRole('dialog', {
    name: 'Run segment narration again?'
  });
  await dialog
    .getByRole('button', { name: 'Run and switch when ready' })
    .dblclick();
  await expect(dialog).toBeHidden();
  // While the request is on its way, Run again waits for it.
  await expect(runAgain).toBeDisabled();
  await runAgain.click({ force: true });
  reply.release();
  await expect(
    page.getByText(
      'Segment narration is already queued or running. Wait for it to finish, or cancel it on its stage or in Activity & logs, then run it again.'
    )
  ).toBeVisible();
  await expect(runAgain).toBeEnabled();
  expect(runs).toEqual([1]);
});

test('a counted re-run posts no settings, so it resolves the counted ones', async ({
  page
}) => {
  const id = await openSession(page);
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/impact*`,
    (route: Route) => route.fulfill({ json: plainImpact })
  );
  const bodies: unknown[] = [];
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/run`,
    (route: Route) => {
      bodies.push(route.request().postDataJSON());
      return route.fulfill({
        status: 409,
        json: {
          error: {
            code: 'stage_already_running',
            message: 'Segment narration is already queued or running.',
            details: null,
            request_id: 'request-2'
          }
        }
      });
    }
  );
  const runAgain = await gotoSegmentNarration(page, id);
  // Opening the stage's settings keeps a client copy of them.
  const card = page.locator('article').filter({
    has: page.getByRole('heading', { name: 'Segment narration', exact: true })
  });
  await card.getByRole('button', { name: 'Settings', exact: true }).click();
  const settings = page.getByRole('dialog', { name: 'Segment narration' });
  await expect(settings).toHaveAttribute('aria-busy', 'false');
  await settings.getByRole('button', { name: 'Close stage settings' }).click();
  await expect(settings).toBeHidden();
  await runAgain.click();
  await page
    .getByRole('dialog', { name: 'Run segment narration again?' })
    .getByRole('button', { name: 'Run and switch when ready' })
    .click();
  await expect.poll(() => bodies.length).toBe(1);
  expect(bodies).toEqual([{}]);
});

test('a stale Segment narration audio count does not leak into another stages confirmation', async ({
  page
}) => {
  await login(page);
  const id = await createSession(page);
  const cleaned = {
    ...prepared,
    id: 'clean-1',
    kind: 'text',
    role: 'clean_text',
    raw_role: 'clean_text',
    path: '/fake/clean.txt',
    relative_path: 'clean.txt',
    mime_type: 'text/plain',
    content_hash: 'hash-clean'
  };
  await page.route(`**/api/v1/sessions/${id}/workflow`, (route: Route) =>
    route.fulfill({
      json: {
        session_id: id,
        workflow_kind: 'audiobook',
        workflow_preset: 'default',
        revision: 1,
        sources: [],
        stages: [
          {
            number: 1,
            key: 'clean_source',
            title: 'Clean source',
            explanation: 'Clean source explanation.',
            status: 'completed',
            executable: true,
            included: true,
            artifacts: [cleaned],
            artifact: cleaned,
            selected_artifact_id: cleaned.id,
            selection_revision: 1,
            job_id: null,
            progress: null,
            detail: null,
            usage: null,
            run_metrics: null
          },
          {
            number: 2,
            key: 'prepare_text',
            title: 'Segment narration',
            explanation: 'Segment narration explanation.',
            status: 'completed',
            executable: true,
            included: true,
            artifacts: [prepared],
            artifact: prepared,
            selected_artifact_id: prepared.id,
            selection_revision: 1,
            job_id: null,
            progress: null,
            detail: null,
            usage: null,
            run_metrics: null
          }
        ]
      }
    })
  );
  const heldAudioCount = held();
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/impact*`,
    async (route: Route) => {
      const url = new URL(route.request().url());
      if (url.searchParams.get('audio') !== '1')
        return route.fulfill({ json: plainImpact });
      await heldAudioCount.released;
      return route.fulfill({
        json: {
          ...plainImpact,
          audio_impact: {
            available: true,
            blocks: 100,
            blocks_with_audio: 90,
            blocks_losing_audio: 5,
            blocks_recut: 5
          }
        }
      });
    }
  );
  await page.route(
    `**/api/v1/sessions/${id}/stages/clean_source/impact*`,
    (route: Route) =>
      route.fulfill({
        json: { ...plainImpact, stage_key: 'clean_source' }
      })
  );

  const staleAudioDone = page.waitForResponse(
    (response) =>
      response
        .url()
        .includes(`/api/v1/sessions/${id}/stages/prepare_text/impact`) &&
      new URL(response.url()).searchParams.get('audio') === '1'
  );
  const prepareRunAgain = await gotoSegmentNarration(page, id);
  await prepareRunAgain.click();
  const prepareDialog = page.getByRole('dialog', {
    name: 'Run segment narration again?'
  });
  await expect(prepareDialog).toBeVisible();
  await expect(prepareDialog.getByTestId('rerun-audio-impact')).toHaveText(
    'Counting the blocks that would lose their audio…'
  );
  // Cancel Segment narration dialog while ?audio=1 is still in flight.
  await prepareDialog.getByRole('button', { name: 'Cancel' }).click();
  await expect(prepareDialog).toBeHidden();

  // Open Clean source Run again, then release the held prepare_text ?audio=1 response.
  const cleanCard = page.locator('article').filter({
    has: page.getByRole('heading', { name: 'Clean source', exact: true })
  });
  await expandStageCard(cleanCard);
  await cleanCard
    .getByRole('button', { name: 'Run again', exact: true })
    .click();
  const cleanDialog = page.getByRole('dialog', {
    name: 'Run clean source again?'
  });
  await expect(cleanDialog).toBeVisible();

  heldAudioCount.release();
  await staleAudioDone;
  await expect(cleanDialog.getByTestId('rerun-audio-impact')).toHaveCount(0);
});

test('an HTTP 500 audio impact response leaves counting state and still allows running', async ({
  page
}) => {
  const id = await openSession(page);
  await page.route(
    `**/api/v1/sessions/${id}/stages/prepare_text/impact*`,
    (route: Route) => {
      const url = new URL(route.request().url());
      if (url.searchParams.get('audio') !== '1')
        return route.fulfill({ json: plainImpact });
      return route.fulfill({
        status: 500,
        json: {
          error: {
            code: 'internal_error',
            message: 'Segmentation worker crashed.'
          }
        }
      });
    }
  );
  const runAgain = await gotoSegmentNarration(page, id);
  await runAgain.click();
  const dialog = page.getByRole('dialog', {
    name: 'Run segment narration again?'
  });
  await expect(dialog).toBeVisible();
  const line = dialog.getByTestId('rerun-audio-impact');
  await expect(line).toContainText(
    'The blocks that would lose their audio could not be counted'
  );
  await expect(line).toContainText('You can still run it.');
  await expect(
    dialog.getByRole('button', { name: 'Run and switch when ready' })
  ).toBeEnabled();
});

test('settings mismatch dialog shows Segment narration labels and disables actions while run is pending', async ({
  page
}) => {
  await login(page);
  const id = await createSession(page);
  await page.route(`**/api/v1/sessions/${id}/workflow`, (route: Route) =>
    route.fulfill({
      json: {
        session_id: id,
        workflow_kind: 'audiobook',
        workflow_preset: 'default',
        revision: 1,
        sources: [],
        stages: [
          {
            number: 2,
            key: 'prepare_text',
            title: 'Segment narration',
            explanation: 'Segment narration explanation.',
            status: 'completed',
            executable: true,
            included: true,
            artifacts: [prepared],
            artifact: prepared,
            selected_artifact_id: prepared.id,
            selection_revision: 1,
            job_id: null,
            progress: null,
            detail: null,
            usage: null,
            run_metrics: null
          },
          {
            number: 4,
            key: 'generate_audio',
            title: 'Generate audio',
            explanation: 'Generate audio explanation.',
            status: 'failed',
            executable: true,
            included: true,
            artifacts: [],
            artifact: null,
            selected_artifact_id: null,
            selection_revision: 0,
            job_id: null,
            progress: null,
            detail: null,
            usage: null,
            run_metrics: null
          }
        ]
      }
    })
  );
  await page.route(
    `**/api/v1/sessions/${id}/stages/generate_audio/settings-mismatches`,
    (route: Route) =>
      route.fulfill({
        json: {
          mismatches: [
            {
              stage: 'prepare_text',
              reasons: ['settings_changed'],
              changed_fields: ['audiobook_short_paragraph_words'],
              stored: { audiobook_short_paragraph_words: null },
              current: { audiobook_short_paragraph_words: 2 }
            }
          ]
        }
      })
  );
  const runReply = held();
  const runPosts: unknown[] = [];
  await page.route(
    `**/api/v1/sessions/${id}/stages/generate_audio/run`,
    async (route: Route) => {
      runPosts.push(route.request().postDataJSON());
      await runReply.released;
      return route.fulfill({
        status: 202,
        json: { id: 'job-mismatch-1', status: 'queued' }
      });
    }
  );

  await page.goto(`/sessions/${id}`);
  await expect(page.getByTestId('session-workflow-root')).toHaveAttribute(
    'data-initialized',
    'true',
    { timeout: 60_000 }
  );
  await page.getByRole('button', { name: 'Automatic workflow' }).click();
  const genCard = page.locator('article').filter({
    has: page.getByRole('heading', { name: 'Generate audio', exact: true })
  });
  await genCard.getByRole('button', { name: 'Retry' }).click();

  const dialog = page.getByRole('dialog', {
    name: 'Generate with the selected text?'
  });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText('Segment narration');
  await expect(dialog).toContainText('Join short paragraphs (words): 0 → 2');

  const refreshBtn = dialog.getByRole('button', { name: 'Refresh text first' });
  const reuseBtn = dialog.getByRole('button', {
    name: 'Generate with selected text'
  });
  await refreshBtn.click();
  await expect.poll(() => runPosts.length).toBe(1);
  await expect(refreshBtn).toBeDisabled();
  await expect(reuseBtn).toBeDisabled();
  await reuseBtn.click({ force: true });

  runReply.release();
  await expect(dialog).toBeHidden();
  expect(runPosts).toHaveLength(1);
});
