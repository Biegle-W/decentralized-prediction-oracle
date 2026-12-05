// The LLM path against a mock OpenAI-compatible server (no real model needed):
// strict output validation, fallback to offline-stub-v1, and key hygiene.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { after, before, test } from 'node:test';
import { startEvidenceApi } from '../evidence-api.mjs';
import { LlmOutputError, openMcpClient, parseLlmDecision, resolveCase } from '../harness.mjs';
import { loadCase, tempOutDir } from './support.mjs';

const KEY = 'sk-test-SENTINEL-5f2c9a1e7b';
const IDS = ['E1', 'E2'];
const valid = { answer: 'NO', confidence: 81, rationale: 'The measure was tabled, not adopted.', citations: ['E1'] };

test('parseLlmDecision takes the first JSON object, tolerating fences, leading text and a think block', () => {
  assert.deepEqual(parseLlmDecision(JSON.stringify(valid), IDS), valid);
  assert.deepEqual(parseLlmDecision(`\`\`\`json\n${JSON.stringify(valid)}\n\`\`\``, IDS), valid);
  assert.deepEqual(parseLlmDecision(`<think>weighing {sources}</think>\n${JSON.stringify(valid)}`, IDS), valid);
  assert.deepEqual(parseLlmDecision(`Sure! Here is my decision: ${JSON.stringify(valid)} Hope that helps.`, IDS), valid);
  const braces = { ...valid, rationale: 'Body says "tabled" {not adopted}.' };
  assert.deepEqual(parseLlmDecision(`Note {draft}: ${JSON.stringify(braces)}`, IDS), braces);
});

test('parseLlmDecision rejects malformed output', () => {
  const bad = {
    'not JSON': 'The answer is YES.',
    'first object invalid': `${JSON.stringify({ answer: 'YES' })} ${JSON.stringify(valid)}`,
    'an array, no object': JSON.stringify(['YES', 90, 'E1']),
    'missing key': JSON.stringify({ answer: 'YES', confidence: 90, rationale: 'x' }),
    'extra key': JSON.stringify({ ...valid, reasoning: 'x' }),
    'bad answer': JSON.stringify({ ...valid, answer: 'MAYBE' }),
    'lower-case answer': JSON.stringify({ ...valid, answer: 'yes' }),
    'inherited name toString': JSON.stringify({ ...valid, answer: 'toString' }),
    'inherited name __proto__': JSON.stringify({ ...valid, answer: '__proto__' }),
    'non-string answer': JSON.stringify({ ...valid, answer: 1 }),
    'confidence > 100': JSON.stringify({ ...valid, confidence: 101 }),
    'fractional confidence': JSON.stringify({ ...valid, confidence: 80.5 }),
    'string confidence': JSON.stringify({ ...valid, confidence: '80' }),
    'empty rationale': JSON.stringify({ ...valid, rationale: '  ' }),
    'citations not an array': JSON.stringify({ ...valid, citations: 'E1' }),
    'unknown citation': JSON.stringify({ ...valid, citations: ['E9'] }),
    'uncited YES': JSON.stringify({ ...valid, citations: [] }),
    empty: '',
  };
  for (const [label, text] of Object.entries(bad)) {
    assert.throws(() => parseLlmDecision(text, IDS), LlmOutputError, label);
  }
  assert.throws(() => parseLlmDecision(undefined, IDS), LlmOutputError, 'missing content');
});

// Mock LLM: GET /v1/models and POST /v1/chat/completions. `reply` decides the content.
// Requests without any Authorization header are accepted (keyless self-hosted server);
// a wrong key is rejected.
let reply = () => JSON.stringify(valid);
const seen = [];
const llm = createServer((req, res) => {
  let body = '';
  req.on('data', (chunk) => { body += chunk; });
  req.on('end', () => {
    seen.push({ url: req.url, auth: req.headers.authorization, body: body ? JSON.parse(body) : null });
    res.setHeader('content-type', 'application/json');
    if (req.headers.authorization !== undefined && req.headers.authorization !== `Bearer ${KEY}`) {
      res.statusCode = 401;
      return res.end(JSON.stringify({ error: `bad key ${req.headers.authorization}` }));
    }
    if (req.url === '/v1/models') return res.end(JSON.stringify({ data: [{ id: 'mock-local-model' }] }));
    if (req.url === '/v1/chat/completions') {
      return res.end(JSON.stringify({ choices: [{ message: { role: 'assistant', content: reply(req) } }] }));
    }
    res.statusCode = 404;
    return res.end('{}');
  });
});

let api;
let mcp;
let env;
const out = tempOutDir();

before(async () => {
  api = await startEvidenceApi({ port: 0 });
  mcp = await openMcpClient();
  await new Promise((done) => llm.listen(0, '127.0.0.1', done));
  env = { LLM_API_KEY: KEY, LLM_BASE_URL: `http://127.0.0.1:${llm.address().port}/v1` };
});

after(async () => {
  await mcp.close();
  await api.close();
  await new Promise((done) => llm.close(done));
  out.cleanup();
});

const run = (n, extra = {}) => resolveCase(loadCase(n), { env, mcp, evidenceApiUrl: api.url, outDir: out.dir, ...extra });
const transcriptText = (result) => readFileSync(result.transcriptFile, 'utf8');

const host = () => new URL(env.LLM_BASE_URL).host;

test('a valid LLM reply is used, at temperature 0, with the model from /v1/models', async () => {
  seen.length = 0;
  reply = () => JSON.stringify(valid);
  const result = await run(4);
  assert.equal(result.mode, 'llm');
  assert.equal(result.modelId, `mock-local-model@${host()}`, 'model ID records the host only');
  assert.equal(result.fallbackReason, null);
  assert.deepEqual(result.decision, valid);
  assert.deepEqual(result.proposal, { answer: 'NO', answerCode: 2, confidence: 81, escalated: false });
  const chat = seen.find((r) => r.url === '/v1/chat/completions');
  assert.deepEqual(Object.keys(chat.body).sort(), ['messages', 'model', 'temperature'], 'no provider-specific fields');
  assert.equal(chat.body.temperature, 0);
  assert.equal(chat.body.model, 'mock-local-model');
  assert.equal(chat.auth, `Bearer ${KEY}`, 'the key is sent to the LLM host');
});

test('LLM_API_KEY is optional: without it no Authorization header is sent', async () => {
  seen.length = 0;
  const result = await run(4, { env: { LLM_BASE_URL: env.LLM_BASE_URL } });
  assert.equal(result.mode, 'llm');
  assert.ok(seen.length > 0 && seen.every((r) => r.auth === undefined));
});

test('LLM_MODEL skips model discovery, and the CLI options win over the environment', async () => {
  seen.length = 0;
  const result = await run(4, { env: { ...env, LLM_MODEL: 'pinned-model' } });
  assert.equal(result.modelId, `pinned-model@${host()}`);
  assert.ok(!seen.some((r) => r.url === '/v1/models'));
  const flagged = await run(4, {
    env: { ...env, LLM_BASE_URL: 'http://127.0.0.1:1/v1', LLM_MODEL: 'pinned-model' },
    llm: { baseUrl: env.LLM_BASE_URL, model: 'flag-model' },
  });
  assert.equal(flagged.modelId, `flag-model@${host()}`);
});

test('a low-confidence LLM answer escalates', async () => {
  reply = () => JSON.stringify({ ...valid, answer: 'YES', confidence: 55 });
  const result = await run(3);
  assert.equal(result.mode, 'llm');
  assert.equal(result.proposal.answer, 'UNRESOLVED');
  assert.equal(result.proposal.escalated, true);
});

test('malformed LLM output falls back to offline-stub-v1', async () => {
  reply = () => 'I think the answer is probably yes.';
  const result = await run(4);
  assert.equal(result.mode, 'stub');
  assert.equal(result.modelId, 'offline-stub-v1');
  assert.match(result.fallbackReason, /^Invalid LLM output from mock-local-model: Reply contains no JSON object/);
  assert.deepEqual([result.decision.answer, result.decision.confidence], ['YES', 88]);
});

test('without LLM_BASE_URL no LLM is called (no built-in server address)', async () => {
  seen.length = 0;
  const result = await run(1, { env: { LLM_API_KEY: KEY } });
  assert.equal(result.modelId, 'offline-stub-v1');
  assert.equal(result.fallbackReason, 'LLM_BASE_URL is not set');
  assert.equal(seen.length, 0);
});

test('--offline wins even when an LLM is configured', async () => {
  seen.length = 0;
  const result = await run(1, { offline: true });
  assert.equal(result.modelId, 'offline-stub-v1');
  assert.equal(result.fallbackReason, 'Offline mode requested');
  assert.equal(seen.length, 0);
});

test('the API key never appears in the transcript or the result', async () => {
  const cases = [
    () => JSON.stringify(valid), // normal reply
    (req) => JSON.stringify({ ...valid, rationale: `auth was ${req.headers.authorization}` }), // model echoes the key
    () => '{"answer":', // truncated reply
  ];
  for (const makeReply of cases) {
    reply = makeReply;
    const result = await run(4);
    assert.ok(!transcriptText(result).includes(KEY), 'transcript is free of the key');
    assert.ok(!JSON.stringify(result).includes(KEY), 'result is free of the key');
  }
  // An HTTP error whose body echoes the key: only the status is recorded.
  const result = await run(4, { env: { ...env, LLM_BASE_URL: `${env.LLM_BASE_URL}/wrong` } });
  assert.match(result.fallbackReason, /HTTP 404/);
  assert.ok(!transcriptText(result).includes(KEY));
  const wrongKey = await run(4, { env: { ...env, LLM_API_KEY: `${KEY}-other` } });
  assert.match(wrongKey.fallbackReason, /HTTP 401/);
  assert.ok(!transcriptText(wrongKey).includes(KEY));
});

test('a credential written into LLM_BASE_URL is refused and never recorded', async () => {
  seen.length = 0;
  const secret = 's3cret-in-url-9d41';
  const { port } = new URL(env.LLM_BASE_URL);
  for (const baseUrl of [`http://user:${secret}@127.0.0.1:${port}/v1`, `http://${secret}@127.0.0.1:${port}/v1`]) {
    const result = await run(4, { env: { LLM_BASE_URL: baseUrl, LLM_MODEL: 'm' } });
    assert.equal(result.mode, 'stub');
    assert.equal(result.fallbackReason, 'LLM_BASE_URL must not contain credentials; use LLM_API_KEY');
    assert.ok(!transcriptText(result).includes(secret), 'transcript is free of the URL credential');
    assert.ok(!JSON.stringify(result).includes(secret), 'result is free of the URL credential');
  }
  assert.equal(seen.length, 0, 'no request is sent');
});

test('a failed call records a fixed description, never the raw fetch error', async () => {
  // Nothing listens on port 9: fetch fails with an error that quotes the URL.
  const result = await run(4, { env: { ...env, LLM_BASE_URL: 'http://127.0.0.1:9/v1?token=abc', LLM_MODEL: 'm' } });
  assert.equal(result.fallbackReason, 'LLM call failed: network error');
  assert.ok(!transcriptText(result).includes('token=abc'), 'the query string is dropped');
});

test('a malformed LLM_BASE_URL falls back to offline-stub-v1 instead of throwing', async () => {
  for (const baseUrl of ['not a url', 'ftp://127.0.0.1/v1', 'javascript:alert(1)']) {
    const viaEnv = await run(1, { env: { LLM_BASE_URL: baseUrl, LLM_MODEL: 'm' } });
    assert.equal(viaEnv.modelId, 'offline-stub-v1');
    assert.equal(viaEnv.fallbackReason, 'LLM_BASE_URL is not a valid http(s) URL');
    const viaFlag = await run(1, { env: {}, llm: { baseUrl } });
    assert.equal(viaFlag.fallbackReason, 'LLM_BASE_URL is not a valid http(s) URL');
  }
});
