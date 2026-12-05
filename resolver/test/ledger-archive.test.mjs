import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';
import { archiveTranscript } from '../harness.mjs';
import { tempOutDir } from './support.mjs';

test('archiveTranscript posts the saved transcript JSON to /documents/new', async () => {
  const out = tempOutDir();
  try {
    mkdirSync(out.dir, { recursive: true });
    const file = join(out.dir, 'case-6.json');
    const content = '{"caseId":6,"modelId":"offline-stub-v1"}\n';
    writeFileSync(file, content);
    const seen = [];
    const fetchImpl = async (url, init) => {
      seen.push({ url, method: init.method, body: JSON.parse(init.body) });
      return { status: 202, json: async () => ({ status: 'waiting' }) };
    };
    const warnings = [];
    const outcome = await archiveTranscript(
      { caseId: 6, transcriptFile: file },
      { ledger: 'http://127.0.0.1:5001', instance: 'inst-abc' },
      { fetchImpl, warn: (msg) => warnings.push(msg) },
    );
    assert.deepEqual(outcome, { ok: true, status: 202 });
    assert.deepEqual(warnings, []);
    assert.deepEqual(seen, [{
      url: 'http://127.0.0.1:5001/documents/new',
      method: 'POST',
      body: { instance: 'inst-abc', case_id: '6', kind: 'llm_transcript', content },
    }]);
  } finally {
    out.cleanup();
  }
});

test('archiveTranscript skips cleanly when config has no ledger URL', async () => {
  let called = false;
  const outcome = await archiveTranscript(
    { caseId: 6, transcriptFile: '/unused' },
    { ledger: null, instance: 'inst-abc' },
    { fetchImpl: async () => { called = true; } },
  );
  assert.deepEqual(outcome, { ok: false, skipped: true });
  assert.equal(called, false);
});

test('archiveTranscript warns and never throws on network errors, rejection or non-local URLs', async () => {
  const out = tempOutDir();
  try {
    mkdirSync(out.dir, { recursive: true });
    const file = join(out.dir, 'case-6.json');
    writeFileSync(file, '{"caseId":6}\n');

    const warnings = [];
    const warn = (msg) => warnings.push(msg);

    const netFail = await archiveTranscript(
      { caseId: 6, transcriptFile: file },
      { ledger: 'http://127.0.0.1:5001', instance: 'inst-abc' },
      { fetchImpl: async () => { throw new Error('ECONNREFUSED'); }, warn },
    );
    assert.equal(netFail.ok, false);
    assert.match(warnings.at(-1), /ECONNREFUSED/);

    const rejected = await archiveTranscript(
      { caseId: 6, transcriptFile: file },
      { ledger: 'http://127.0.0.1:5001', instance: 'inst-abc' },
      { fetchImpl: async () => ({ status: 406, json: async () => ({ message: 'Rejected: bad hash' }) }), warn },
    );
    assert.equal(rejected.ok, false);
    assert.match(warnings.at(-1), /HTTP 406: Rejected: bad hash/);

    const remote = await archiveTranscript(
      { caseId: 6, transcriptFile: file },
      { ledger: 'https://ledger.example.org', instance: 'inst-abc' },
      { fetchImpl: async () => { throw new Error('should not call'); }, warn },
    );
    assert.equal(remote.ok, false);
    assert.match(warnings.at(-1), /must be local/);
  } finally {
    out.cleanup();
  }
});
