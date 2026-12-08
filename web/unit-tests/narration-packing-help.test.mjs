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

test('the short-paragraph join help names the heading-style exception', () => {
  const text = source.replace(/\s+/g, ' ');
  const field = text.slice(
    text.indexOf('name="audiobook_short_paragraph_words"')
  );
  const description = field.slice(
    field.indexOf('description="'),
    field.indexOf('/>')
  );
  const paragraph = text.slice(text.indexOf('<p id={helpId}'));
  for (const help of [description, paragraph]) {
    assert.match(
      help,
      /heading-style paragraph \(a short line with no closing punctuation/
    );
    assert.match(help, /is never joined/);
  }
  // A name with no full stop is a heading-style line, so it is not joined.
  assert.doesNotMatch(description, /a name on a line of its own/);
});
