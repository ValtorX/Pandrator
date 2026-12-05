import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';
import { URL } from 'node:url';
import ts from 'typescript';

const source = readFileSync(
  new URL('../src/lib/WorkflowRunDialogs.svelte', import.meta.url),
  'utf8'
);
const script = source.slice(
  source.indexOf('>') + 1,
  source.indexOf('</script>')
);
const ast = ts.createSourceFile(
  'dialogs.ts',
  script,
  ts.ScriptTarget.Latest,
  true,
  ts.ScriptKind.TS
);
const names = new Set([
  'mismatchFieldLabel',
  'mismatchStageLabel',
  'changedSetting'
]);
const functions = ast.statements.filter(
  (node) => ts.isFunctionDeclaration(node) && names.has(node.name?.text)
);
assert.equal(functions.length, names.size);
const code = ts.transpileModule(
  functions.map((node) => node.getText(ast)).join('\n'),
  {
    compilerOptions: {
      target: ts.ScriptTarget.ES2022,
      module: ts.ModuleKind.None
    }
  }
).outputText;

const env = {};
vm.runInContext(code, vm.createContext(env));

assert.equal(env.mismatchStageLabel('prepare_text'), 'Segment narration');
assert.equal(
  env.mismatchFieldLabel('audiobook_short_paragraph_words'),
  'Join short paragraphs (words)'
);
assert.equal(
  env.mismatchFieldLabel('audiobook_sentence_packing'),
  'Narration packing'
);
assert.equal(
  env.mismatchFieldLabel('audiobook_dialogue_merge_allowed'),
  'Dialogue turn merging'
);
assert.equal(
  env.mismatchFieldLabel('custom_unknown_key'),
  'custom unknown key'
);

assert.equal(
  env.changedSetting(
    {
      stage: 'prepare_text',
      stored: { audiobook_short_paragraph_words: null },
      current: { audiobook_short_paragraph_words: 2 }
    },
    'audiobook_short_paragraph_words'
  ),
  'Join short paragraphs (words): 0 → 2'
);
assert.equal(
  env.changedSetting(
    {
      stage: 'prepare_text',
      stored: { audiobook_short_paragraph_words: 2 },
      current: { audiobook_short_paragraph_words: null }
    },
    'audiobook_short_paragraph_words'
  ),
  'Join short paragraphs (words): 2 → 0'
);
assert.equal(
  env.changedSetting(
    {
      stage: 'prepare_text',
      stored: {},
      current: { audiobook_short_paragraph_words: 2 }
    },
    'audiobook_short_paragraph_words'
  ),
  'Join short paragraphs (words): 0 → 2'
);
assert.equal(
  env.changedSetting(
    {
      stage: 'prepare_text',
      stored: { audiobook_chunking: null },
      current: { audiobook_chunking: 'manual' }
    },
    'audiobook_chunking'
  ),
  'Chunking mode: default → manual'
);
assert.equal(
  env.changedSetting(
    {
      stage: 'prepare_text',
      stored: { audiobook_chunk_budget: { target_chars: 250 } },
      current: { audiobook_chunk_budget: { target_chars: 350 } }
    },
    'audiobook_chunk_budget'
  ),
  'Chunk budget changed'
);

const buttons = [...source.matchAll(/<button\b[\s\S]*?<\/button>/g)].map(
  (match) => match[0]
);
const refreshButton = buttons.find((tag) =>
  tag.includes('onclick={() => onrefresh(pendingMismatch)}')
);
assert.ok(refreshButton, 'Refresh button tag found');
assert.match(refreshButton, /disabled=\{runPending\}/);

const reuseButton = buttons.find((tag) =>
  tag.includes('onclick={() => onreuse(pendingMismatch)}')
);
assert.ok(reuseButton, 'Reuse button tag found');
assert.match(reuseButton, /disabled=\{runPending\}/);

console.log(
  'workflow-run-dialogs: mismatch formatting and pending guard passed'
);
