import { expect, test, type Page, type Route } from '@playwright/test';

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
      name: `Source replacement ${crypto.randomUUID()}`,
      workflow_kind: 'audiobook'
    }
  });
  expect(response.ok()).toBeTruthy();
  return (await response.json()).id as string;
}

function mockSourceState(id: string, filename = 'book-v1.epub') {
  return {
    session_id: id,
    session_revision: 4,
    primary: {
      artifact_id: 'art-primary-1',
      source_asset_id: 'asset-primary-1',
      attachment_id: 'att-1',
      filename,
      profile: 'document',
      size_bytes: 20480,
      content_hash: 'hash-1'
    },
    media: null,
    blocked_reason: null,
    subtitle: {
      supported: false,
      source_asset_id: null,
      adoption_required: false,
      cue_count: 0,
      can_align: false,
      word_timing_artifact_id: null,
      alignment_note: null
    }
  };
}

const replacementAsset = {
  id: 'asset-replacement-2',
  artifact_id: 'art-replacement-2',
  display_name: 'book-repacked.epub',
  kind: 'epub',
  mime_type: 'application/epub+zip',
  size_bytes: 20512,
  content_hash: 'hash-2',
  state: 'current',
  created_at: '2026-01-02T03:04:05Z',
  updated_at: '2026-01-02T03:04:05Z',
  revision: 1,
  reference_count: 0
};

async function openSourceCard(
  page: Page,
  previewPayload: Record<string, unknown>,
  changePayload: Record<string, unknown>
) {
  await login(page);
  const id = await createSession(page);
  let replaced = false;
  await page.route(`**/api/v1/sessions/${id}/sources/status`, (route: Route) =>
    route.fulfill({
      json: mockSourceState(
        id,
        replaced ? replacementAsset.display_name : 'book-v1.epub'
      )
    })
  );
  await page.route('**/api/v1/sources*', (route: Route) =>
    route.fulfill({ json: { items: [replacementAsset], total: 1 } })
  );
  await page.route(
    `**/api/v1/sessions/${id}/sources/change-preview`,
    (route: Route) => route.fulfill({ json: previewPayload })
  );
  await page.route(
    `**/api/v1/sessions/${id}/sources/change`,
    (route: Route) => {
      replaced = true;
      return route.fulfill({
        json: {
          ...mockSourceState(id, replacementAsset.display_name),
          ...changePayload
        }
      });
    }
  );

  await page.goto(`/sessions/${id}`);
  await expect(page.getByTestId('session-workflow-root')).toHaveAttribute(
    'data-initialized',
    'true',
    { timeout: 60_000 }
  );

  const sourceCard = page.getByRole('region', { name: 'Project source' });
  await expect(sourceCard.getByText('book-v1.epub')).toBeVisible();
  await sourceCard.getByRole('button', { name: 'Replace source…' }).click();
  await page.getByRole('button', { name: /Source library/ }).click();
  const reusableSelect = page.getByLabel('Reusable source');
  await expect(reusableSelect).toBeEnabled();
  await reusableSelect.selectOption(replacementAsset.id);
  await page.getByRole('button', { name: 'Review replacement' }).click();
  return sourceCard;
}

test('identical-text primary replacement shows non-destructive copy and preserved status', async ({
  page
}) => {
  const sourceCard = await openSourceCard(
    page,
    {
      session_revision: 4,
      impact_token: 'tok-same-text',
      destructive: false,
      text_unchanged: true,
      blocked_reason: null,
      counts: {},
      artifact_counts: {},
      derived_files: 0,
      shared_files_retained: 0
    },
    {
      unchanged: false,
      text_unchanged: true,
      removed: {}
    }
  );

  const dialog = page.getByRole('dialog', {
    name: 'Replace source without resetting?'
  });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByText(/same extracted text/i)).toBeVisible();
  await expect(dialog.getByText(/text documents/i)).toHaveCount(0);
  const confirm = dialog.getByRole('button', {
    name: 'Replace source',
    exact: true
  });
  await expect(confirm).toBeVisible();
  await confirm.click();

  await expect(dialog).toBeHidden();
  await expect(sourceCard.getByRole('status')).toHaveText(
    'Source updated. The text is unchanged, so existing text versions, speech plans and generated takes were kept.'
  );
});

test('changed-text primary replacement keeps destructive reset warning and status', async ({
  page
}) => {
  const sourceCard = await openSourceCard(
    page,
    {
      session_revision: 4,
      impact_token: 'tok-changed-text',
      destructive: true,
      text_unchanged: false,
      blocked_reason: null,
      counts: { documents: 2, generation_plans: 1, generation_runs: 3 },
      artifact_counts: { clean_text: 1, prepared_text: 1 },
      derived_files: 12,
      shared_files_retained: 1
    },
    {
      unchanged: false,
      text_unchanged: false,
      removed: { documents: 2, generation_plans: 1, generation_runs: 3 }
    }
  );

  const dialog = page.getByRole('dialog', {
    name: 'Replace source and reset this project?'
  });
  await expect(dialog).toBeVisible();
  await expect(
    dialog.getByText(
      /2 text documents · 1 speech-plan histories · 3 audio runs · 12 derived files/
    )
  ).toBeVisible();
  const confirm = dialog.getByRole('button', {
    name: 'Replace source and reset',
    exact: true
  });
  await expect(confirm).toBeVisible();
  await confirm.click();

  await expect(dialog).toBeHidden();
  await expect(sourceCard.getByRole('status')).toHaveText(
    'Source replaced. The previous derived workflow has been reset.'
  );
});

test('source preview opens in the modal top layer even inside a locked stage', async ({
  page
}) => {
  await login(page);
  const id = await createSession(page);
  await page.route(`**/api/v1/sessions/${id}/sources/status`, (route: Route) =>
    route.fulfill({ json: mockSourceState(id) })
  );
  await page.route(
    '**/api/v1/artifacts/art-primary-1/content*',
    (route: Route) =>
      route.fulfill({
        status: 200,
        contentType: 'text/plain',
        body: 'Chapter 1\n\nPreview content.'
      })
  );

  await page.goto(`/sessions/${id}`);
  await expect(page.getByTestId('session-workflow-root')).toHaveAttribute(
    'data-initialized',
    'true',
    { timeout: 60_000 }
  );

  const sourceCard = page.getByRole('region', { name: 'Project source' });
  await expect(sourceCard.getByText('book-v1.epub')).toBeVisible();
  await sourceCard
    .getByRole('button', { name: 'Preview', exact: true })
    .click();

  const previewDialog = page.locator('dialog[data-review-workspace]');
  await expect(previewDialog).toBeVisible();
  expect(await previewDialog.evaluate((node) => node.matches(':modal'))).toBe(
    true
  );
});

test('cancelling the source picker discards a late preview and overlapping previews stay blocked', async ({
  page
}) => {
  await login(page);
  const id = await createSession(page);
  await page.route(`**/api/v1/sessions/${id}/sources/status`, (route: Route) =>
    route.fulfill({ json: mockSourceState(id) })
  );
  await page.route('**/api/v1/sources*', (route: Route) =>
    route.fulfill({ json: { items: [replacementAsset], total: 1 } })
  );

  let releaseFirst: () => void = () => {};
  const firstHeld = new Promise<void>((resolve) => (releaseFirst = resolve));
  let releaseSecond: () => void = () => {};
  const secondHeld = new Promise<void>((resolve) => (releaseSecond = resolve));
  let previewCalls = 0;
  await page.route(
    `**/api/v1/sessions/${id}/sources/change-preview`,
    async (route: Route) => {
      const call = ++previewCalls;
      if (call === 1) {
        await firstHeld;
        return route.fulfill({
          json: {
            session_revision: 4,
            impact_token: 'tok-late',
            destructive: false,
            text_unchanged: true,
            blocked_reason: null,
            counts: {},
            artifact_counts: {},
            derived_files: 0,
            shared_files_retained: 0
          }
        });
      }
      if (call === 2) {
        await secondHeld;
        return route.fulfill({
          status: 500,
          json: { error: { message: 'late preview failure' } }
        });
      }
      return route.fulfill({
        json: {
          session_revision: 4,
          impact_token: 'tok-remove',
          destructive: true,
          text_unchanged: false,
          blocked_reason: null,
          counts: {},
          artifact_counts: {},
          derived_files: 0,
          shared_files_retained: 0
        }
      });
    }
  );

  await page.goto(`/sessions/${id}`);
  await expect(page.getByTestId('session-workflow-root')).toHaveAttribute(
    'data-initialized',
    'true',
    { timeout: 60_000 }
  );

  const sourceCard = page.getByRole('region', { name: 'Project source' });
  await sourceCard.getByRole('button', { name: 'Replace source…' }).click();
  await page.getByRole('button', { name: /Source library/ }).click();
  const reusableSelect = page.getByLabel('Reusable source');
  await expect(reusableSelect).toBeEnabled();
  await reusableSelect.selectOption(replacementAsset.id);
  await page.getByRole('button', { name: 'Review replacement' }).click();
  await expect.poll(() => previewCalls).toBe(1);

  // Close the picker while the first preview is still in flight; late response must be discarded.
  const firstPreviewDone = page.waitForResponse((response) =>
    response.url().includes(`/api/v1/sessions/${id}/sources/change-preview`)
  );
  await page.getByRole('button', { name: 'Close source picker' }).click();
  releaseFirst();
  await firstPreviewDone;
  await expect(
    page.getByRole('dialog', { name: /Replace source/ })
  ).toHaveCount(0);

  // Repeat with a late rejection after picker close: no error alert leaks onto the card.
  await sourceCard.getByRole('button', { name: 'Replace source…' }).click();
  await page.getByRole('button', { name: /Source library/ }).click();
  await expect(page.getByLabel('Reusable source')).toBeEnabled();
  await page.getByLabel('Reusable source').selectOption(replacementAsset.id);
  const secondPreviewDone = page.waitForResponse((response) =>
    response.url().includes(`/api/v1/sessions/${id}/sources/change-preview`)
  );
  await page.getByRole('button', { name: 'Review replacement' }).click();
  await expect.poll(() => previewCalls).toBe(2);
  await page.getByRole('button', { name: 'Close source picker' }).click();
  releaseSecond();
  await secondPreviewDone;
  await expect(sourceCard.getByRole('alert')).toHaveCount(0);

  // Overlapping clicks on Remove source while a preview is in flight stay disabled/blocked.
  let releaseThird: () => void = () => {};
  const thirdHeld = new Promise<void>((resolve) => (releaseThird = resolve));
  await page.unroute(`**/api/v1/sessions/${id}/sources/change-preview`);
  let removeCalls = 0;
  await page.route(
    `**/api/v1/sessions/${id}/sources/change-preview`,
    async (route: Route) => {
      removeCalls++;
      await thirdHeld;
      return route.fulfill({
        json: {
          session_revision: 4,
          impact_token: 'tok-remove',
          destructive: true,
          text_unchanged: false,
          blocked_reason: null,
          counts: {},
          artifact_counts: {},
          derived_files: 0,
          shared_files_retained: 0
        }
      });
    }
  );
  const removeBtn = sourceCard.getByRole('button', { name: 'Remove source…' });
  const replaceBtn = sourceCard.getByRole('button', {
    name: 'Replace source…'
  });
  await removeBtn.click();
  await expect(removeBtn).toBeDisabled();
  await expect(replaceBtn).toBeDisabled();
  await removeBtn.click({ force: true });
  expect(removeCalls).toBe(1);
  releaseThird();
  await expect(
    page.getByRole('dialog', { name: 'Remove source and reset this project?' })
  ).toBeVisible();
});

test('source picker and replacement confirmation dialogs portal outside stage-locked onto document.body', async ({
  page
}) => {
  await login(page);
  const id = await createSession(page);
  await page.route(`**/api/v1/sessions/${id}/sources/status`, (route: Route) =>
    route.fulfill({ json: mockSourceState(id) })
  );
  await page.route('**/api/v1/sources*', (route: Route) =>
    route.fulfill({ json: { items: [replacementAsset], total: 1 } })
  );
  await page.route(
    `**/api/v1/sessions/${id}/sources/change-preview`,
    (route: Route) =>
      route.fulfill({
        json: {
          session_revision: 4,
          impact_token: 'tok-portal',
          destructive: false,
          text_unchanged: true,
          blocked_reason: null,
          counts: {},
          artifact_counts: {},
          derived_files: 0,
          shared_files_retained: 0
        }
      })
  );

  await page.goto(`/sessions/${id}`);
  await expect(page.getByTestId('session-workflow-root')).toHaveAttribute(
    'data-initialized',
    'true',
    { timeout: 60_000 }
  );

  // Confirm the source card itself lives inside a .stage-locked ancestor.
  const sourceCard = page.getByRole('region', { name: 'Project source' });
  await expect(sourceCard.getByText('book-v1.epub')).toBeVisible();
  expect(
    await sourceCard.evaluate((node) => node.closest('.stage-locked') !== null)
  ).toBe(true);

  // Open AddSourceDialog and verify it is portaled out of .stage-locked onto document.body.
  await sourceCard.getByRole('button', { name: 'Replace source…' }).click();
  const pickerDialog = page.getByRole('dialog', { name: 'Add a source' });
  await expect(pickerDialog).toBeVisible();
  const pickerPlacement = await pickerDialog.evaluate((node) => ({
    insideLocked: node.closest('.stage-locked') !== null,
    portalIsDirectChildOfBody:
      node.parentElement?.parentElement?.parentElement === document.body
  }));
  expect(pickerPlacement).toEqual({
    insideLocked: false,
    portalIsDirectChildOfBody: true
  });

  // Proceed to the confirmation dialog and verify it is also portaled onto document.body.
  await page.getByRole('button', { name: /Source library/ }).click();
  const reusableSelect = page.getByLabel('Reusable source');
  await expect(reusableSelect).toBeEnabled();
  await reusableSelect.selectOption(replacementAsset.id);
  await page.getByRole('button', { name: 'Review replacement' }).click();
  const confirmDialog = page.getByRole('dialog', {
    name: 'Replace source without resetting?'
  });
  await expect(confirmDialog).toBeVisible();
  const confirmPlacement = await confirmDialog.evaluate((node) => ({
    insideLocked: node.closest('.stage-locked') !== null,
    portalIsDirectChildOfBody:
      node.parentElement?.parentElement?.parentElement === document.body
  }));
  expect(confirmPlacement).toEqual({
    insideLocked: false,
    portalIsDirectChildOfBody: true
  });
});

test('closing the source picker while an upload is in flight skips preview and confirmation', async ({
  page
}) => {
  await login(page);
  const id = await createSession(page);
  await page.route(`**/api/v1/sessions/${id}/sources/status`, (route: Route) =>
    route.fulfill({ json: mockSourceState(id) })
  );

  let releaseUpload: () => void = () => {};
  const uploadHeld = new Promise<void>((resolve) => (releaseUpload = resolve));
  let uploadCalls = 0;
  await page.route('**/api/v1/uploads', async (route: Route) => {
    uploadCalls += 1;
    await uploadHeld;
    return route.fulfill({
      status: 201,
      json: {
        artifact_id: replacementAsset.artifact_id,
        source_asset_id: replacementAsset.id
      }
    });
  });

  let previewCalls = 0;
  await page.route(
    `**/api/v1/sessions/${id}/sources/change-preview`,
    (route: Route) => {
      previewCalls += 1;
      return route.fulfill({
        json: {
          session_revision: 4,
          impact_token: 'tok-upload-late',
          destructive: false,
          text_unchanged: true,
          blocked_reason: null,
          counts: {},
          artifact_counts: {},
          derived_files: 0,
          shared_files_retained: 0
        }
      });
    }
  );

  await page.goto(`/sessions/${id}`);
  await expect(page.getByTestId('session-workflow-root')).toHaveAttribute(
    'data-initialized',
    'true',
    { timeout: 60_000 }
  );

  const sourceCard = page.getByRole('region', { name: 'Project source' });
  await sourceCard.getByRole('button', { name: 'Replace source…' }).click();
  await page.getByRole('button', { name: /Paste text/ }).click();
  await page
    .getByPlaceholder('Paste text here…')
    .fill('Chapter 1\n\nLate upload text.');
  const uploadDone = page.waitForResponse((response) =>
    response.url().includes('/api/v1/uploads')
  );
  await page.getByRole('button', { name: 'Review replacement' }).click();
  await expect.poll(() => uploadCalls).toBe(1);

  // Close the picker before uploadManagedFile resolves, then reopen it to verify
  // the late upload resolution neither triggers change-preview nor closes the reopened picker.
  await page.getByRole('button', { name: 'Close source picker' }).click();
  await expect(page.getByRole('dialog', { name: 'Add a source' })).toHaveCount(
    0
  );
  await sourceCard.getByRole('button', { name: 'Replace source…' }).click();
  const reopenedPicker = page.getByRole('dialog', { name: 'Add a source' });
  await expect(reopenedPicker).toBeVisible();

  // Resolve the upload; late onpick/onclose must be ignored with zero change-preview calls.
  releaseUpload();
  await uploadDone;
  await expect(reopenedPicker).toBeVisible();
  expect(previewCalls).toBe(0);
  await expect(
    page.getByRole('dialog', { name: /Replace source/ })
  ).toHaveCount(0);
});
