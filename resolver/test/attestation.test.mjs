import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { after, before, test } from 'node:test';
import { AbiCoder, keccak256 } from '../../web/vendor/ethers.min.js';
import { startEvidenceApi } from '../evidence-api.mjs';
import { attest, canonicalJson, digest, openMcpClient, resolveCase } from '../harness.mjs';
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

test('attestation is keccak256(abi.encode(modelId, promptHash, evidenceDigest, transcriptHash))', () => {
  const input = {
    modelId: 'offline-stub-v1',
    promptHash: `0x${'11'.repeat(32)}`,
    evidenceDigest: `0x${'22'.repeat(32)}`,
    transcriptHash: `0x${'33'.repeat(32)}`,
  };
  const manual = keccak256(AbiCoder.defaultAbiCoder().encode(
    ['string', 'bytes32', 'bytes32', 'bytes32'],
    [input.modelId, input.promptHash, input.evidenceDigest, input.transcriptHash],
  ));
  assert.equal(attest(input), manual);
  for (const key of Object.keys(input)) {
    const changed = { ...input, [key]: key === 'modelId' ? 'other-model' : `0x${'44'.repeat(32)}` };
    assert.notEqual(attest(changed), manual, `${key} is bound by the attestation`);
  }
});

test('canonical JSON ignores key order', () => {
  assert.equal(canonicalJson({ b: 1, a: [{ d: 2, c: 3 }] }), '{"a":[{"c":3,"d":2}],"b":1}');
  assert.equal(digest({ b: 1, a: 2 }), digest({ a: 2, b: 1 }));
});

test('canonical JSON treats undefined and functions as JSON.stringify does', () => {
  const value = { a: undefined, b: 1, f() {}, list: [undefined, () => 0, 2], nested: { x: undefined } };
  assert.equal(canonicalJson(value), '{"b":1,"list":[null,null,2],"nested":{}}');
  // A value that went through a save/load cycle hashes the same as the original.
  assert.equal(digest(JSON.parse(JSON.stringify(value))), digest(value));
});

test('two runs of the same case give identical digests and attestation', async () => {
  const runs = [];
  for (let i = 0; i < 2; i += 1) {
    runs.push(await resolveCase(loadCase(1), { offline: true, mcp, evidenceApiUrl: api.url, outDir: out.dir }));
  }
  for (const key of ['evidenceDigest', 'promptHash', 'transcriptHash', 'attestation']) {
    assert.match(runs[0][key], /^0x[0-9a-f]{64}$/);
    assert.equal(runs[0][key], runs[1][key], key);
  }
});

test('the saved transcript re-hashes to its transcriptHash and attestation', async () => {
  const result = await resolveCase(loadCase(3), { offline: true, mcp, evidenceApiUrl: api.url, outDir: out.dir });
  const saved = JSON.parse(readFileSync(result.transcriptFile, 'utf8'));
  const { transcriptHash, attestation, reportURI, recordedAt, signer, signature, ...core } = saved;
  assert.ok(recordedAt && reportURI);
  assert.equal(digest(core), transcriptHash);
  assert.equal(digest(saved.evidence), saved.evidenceDigest);
  assert.equal(digest(saved.messages), saved.promptHash);
  assert.equal(attest({ modelId: saved.modelId, promptHash: saved.promptHash, evidenceDigest: saved.evidenceDigest, transcriptHash }), attestation);
});

test('different evidence gives a different evidence digest and attestation', async () => {
  const west = await resolveCase(loadCase(1), { offline: true, mcp, evidenceApiUrl: api.url, outDir: out.dir });
  const north = await resolveCase(loadCase(6), { offline: true, mcp, evidenceApiUrl: api.url, outDir: out.dir });
  assert.notEqual(west.evidenceDigest, north.evidenceDigest);
  assert.notEqual(west.attestation, north.attestation);
});
