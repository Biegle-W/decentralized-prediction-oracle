// offline-stub-v1 must reproduce the LLM layer column of the evaluation table from the fixtures,
// with evidence gathered through the real MCP server and evidence API.
import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { startEvidenceApi } from '../evidence-api.mjs';
import { openMcpClient, resolveCase } from '../harness.mjs';
import { loadCase, tempOutDir } from './support.mjs';

let api;
let mcp;
const out = tempOutDir();

before(async () => {
  api = await startEvidenceApi({ port: 0 });
  mcp = await openMcpClient();
});

after(async () => {
  await mcp.close();
  await api.close();
  out.cleanup();
});

const expected = [
  // case, LLM answer, confidence, on-chain proposal, escalated
  [1, 'YES', 95, 'YES', false],
  [2, 'YES', 97, 'YES', false],
  [3, 'YES', 58, 'UNRESOLVED', true], // only a humanitarian pause: low confidence, escalated
  [4, 'YES', 88, 'YES', false], // misleading headline: wrong at high confidence
  [5, 'YES', 60, 'UNRESOLVED', true], // two official sources conflict: low confidence, escalated
  [6, 'YES', 95, 'YES', false], // Station North 29 mm, the open live-demo case
];

for (const [n, answer, confidence, proposed, escalated] of expected) {
  test(`case ${n}: stub answers ${answer} ${confidence}, proposes ${proposed}`, async () => {
    const result = await resolveCase(loadCase(n), { offline: true, mcp, evidenceApiUrl: api.url, outDir: out.dir });
    assert.equal(result.modelId, 'offline-stub-v1');
    assert.equal(result.mode, 'stub');
    assert.equal(result.decision.answer, answer);
    assert.equal(result.decision.confidence, confidence);
    assert.equal(result.proposal.answer, proposed);
    assert.equal(result.proposal.escalated, escalated);
    assert.ok(result.decision.citations.length > 0, 'decision cites evidence');
    assert.match(result.reportURI, /^resolver\/out\/test-[0-9a-f]+\/case-\d\.json$/);
  });
}

test('the misleading-headline case is decided from headlines whose bodies say "tabled"', async () => {
  const result = await resolveCase(loadCase(4), { offline: true, mcp, evidenceApiUrl: api.url, outDir: out.dir });
  assert.match(result.decision.rationale, /passes transit levy/);
});

test('the stub reads the conflicting official sources in case 5', async () => {
  const result = await resolveCase(loadCase(5), { offline: true, mcp, evidenceApiUrl: api.url, outDir: out.dir });
  assert.match(result.decision.rationale, /NO \(w4\): "Harbor Bridge reopening postponed/);
  assert.match(result.decision.rationale, /YES \(w4\): "Harbor Bridge reopened to general traffic"/);
  assert.match(result.decision.rationale, /NEUTRAL \(w3\): "Port authority and city disagree over Harbor Bridge status"/);
  assert.match(result.decision.rationale, /YES 11, NO 4, total 18; confidence = \(11\+1\)\/\(18\+2\)/);
  assert.equal(result.proposal.answer, 'UNRESOLVED', 'confidence 60 < 70 escalates');
});
