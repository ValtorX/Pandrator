import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { URL } from 'node:url';

const source = readFileSync(
  new URL('../src/lib/NarrationPackingSettings.svelte', import.meta.url),
  'utf8'
);

test('the short-paragraph join help says it needs sentence appending', () => {
  const field = source.slice(
    source.indexOf('name="audiobook_short_paragraph_words"')
  );
  const description = field.slice(
    field.indexOf('description="'),
    field.indexOf('/>')
  );
  assert.match(
    description.replace(/\s+/g, ' '),
    /has no effect while sentence appending, which joins short sentences, is off/
  );
});
