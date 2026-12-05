import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { startEvidenceApi } from '../evidence-api.mjs';
import { createServer } from 'node:http';
import { assertPlanMatchesCase, collectEvidence, createSafeFetch, readCaseFromChain, resolveCase } from '../harness.mjs';
import { loadCase, tempOutDir } from './support.mjs';

let api;
before(async () => {
  api = await startEvidenceApi({ port: 0 });
});
after(() => api.close());

test('safeFetch rejects a host that is not on the allowlist', async () => {
  const safeFetch = createSafeFetch([api.url]);
  await assert.rejects(safeFetch('https://example.com/weather/station-west'), /Blocked by network allowlist: https:\/\/example\.com/);
});

test('safeFetch matches the full origin: another port on the same host is blocked', async () => {
  const safeFetch = createSafeFetch(['http://127.0.0.1:1']);
  await assert.rejects(safeFetch(`${api.url}/health`), /Blocked by network allowlist/);
});

test('safeFetch reaches an allowlisted origin', async () => {
  const response = await createSafeFetch([api.url])(`${api.url}/weather/station-west`);
  assert.equal(response.status, 200);
  assert.equal((await response.json()).rainfallMm, 31);
});

test('an evidence plan cannot send the harness to another host', async () => {
  const hostile = { ...loadCase(1), evidence: [{ via: 'api', path: 'https://attacker.example/steal' }] };
  await assert.rejects(collectEvidence(hostile, { mcp: {}, evidenceApiUrl: api.url }), /Blocked by network allowlist/);
});

// A local stand in for an LLM server that counts the requests it gets and replies with
// something that is not a valid answer, so the run falls back to the stub.
async function countingServer(handler = (req, res) => res.end('not json')) {
  let hits = 0;
  const server = createServer((req, res) => {
    hits += 1;
    handler(req, res);
  });
  await new Promise((done) => server.listen(0, '127.0.0.1', done));
  return { url: `http://127.0.0.1:${server.address().port}`, hits: () => hits, close: () => new Promise((done) => server.close(done)) };
}

test('safeFetch refuses to follow a redirect, even from an allowlisted host', async () => {
  const redirector = await countingServer((req, res) => {
    res.writeHead(302, { location: 'https://example.com/' });
    res.end();
  });
  try {
    await assert.rejects(createSafeFetch([redirector.url])(`${redirector.url}/go`));
    assert.equal(redirector.hits(), 1);
  } finally {
    await redirector.close();
  }
});

test('the LLM host is contacted only when it is configured and the run is not offline', async () => {
  const llm = await countingServer();
  const out = tempOutDir();
  try {
    const env = { LLM_BASE_URL: `${llm.url}/v1`, LLM_MODEL: 'test-model', LLM_TIMEOUT_MS: '2000' };
    const offline = await resolveCase(loadCase(1), { env, offline: true, evidenceApiUrl: api.url, outDir: out.dir });
    assert.equal(offline.modelId, 'offline-stub-v1');
    assert.equal(llm.hits(), 0, 'offline run never calls the LLM host');
    const unset = await resolveCase(loadCase(1), { env: {}, evidenceApiUrl: api.url, outDir: out.dir });
    assert.equal(unset.modelId, 'offline-stub-v1');
    assert.equal(llm.hits(), 0, 'no LLM_BASE_URL, no call');
    const online = await resolveCase(loadCase(1), { env, evidenceApiUrl: api.url, outDir: out.dir });
    assert.ok(llm.hits() >= 1, 'the configured host is called');
    assert.equal(online.modelId, 'offline-stub-v1'); // the reply was not valid, so the stub decided
    assert.ok(online.fallbackReason);
  } finally {
    out.cleanup();
    await llm.close();
  }
});

test('an unreachable LLM host makes the run fall back to the stub', async () => {
  const out = tempOutDir();
  try {
    const env = { LLM_API_KEY: 'test-key', LLM_BASE_URL: 'http://127.0.0.1:1/v1', LLM_TIMEOUT_MS: '2000' };
    const result = await resolveCase(loadCase(1), { env, evidenceApiUrl: api.url, outDir: out.dir });
    assert.equal(result.modelId, 'offline-stub-v1');
    assert.match(result.fallbackReason, /^LLM call failed/);
  } finally {
    out.cleanup();
  }
});

test('an evidence plan is refused for a case with a different question or rules', () => {
  const plan = loadCase(1);
  assert.doesNotThrow(() => assertPlanMatchesCase(plan, { question: plan.question, rules: plan.rules }));
  assert.throws(() => assertPlanMatchesCase(plan, { question: 'Will it snow in Station East?', rules: plan.rules }), /different question/);
  assert.throws(() => assertPlanMatchesCase(plan, { question: plan.question, rules: 'Other rules' }), /different question/);
});

test('the chain RPC must be local', async () => {
  await assert.rejects(readCaseFromChain({ address: `0x${'00'.repeat(20)}`, abi: [] }, 'http://rpc.example.org:8545', 1), /RPC must be local/);
});

test('transcripts can only be written inside resolver/out/', async () => {
  await assert.rejects(resolveCase(loadCase(1), { offline: true, evidenceApiUrl: api.url, outDir: '/tmp' }), /only be written inside resolver\/out/);
  // The case ID is part of the file name, so it must be a plain positive integer.
  for (const caseId of ['1/../../../../tmp/x', '../x', 0, -1, 1.5, Number.NaN]) {
    const plan = { ...loadCase(1), caseId };
    await assert.rejects(resolveCase(plan, { offline: true, evidenceApiUrl: api.url }), /caseId must be a positive integer/, String(caseId));
  }
});
