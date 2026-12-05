// The signed proposal: the resolver signs its answer, and EventOracle.proposeLLM checks the
// signature. These tests use a throwaway key, so no chain is needed.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import {
  AbiCoder, Signature, TypedDataEncoder, Wallet, concat, getAddress, id, keccak256, verifyTypedData,
} from '../../web/vendor/ethers.min.js';
import { proposalTypedData } from '../harness.mjs';

const TYPE = 'LLMProposal(uint256 caseId,uint8 answer,uint8 confidence,bytes32 evidenceDigest,bytes32 attestation,bytes32 modelIdHash,bytes32 reportURIHash)';
const DOMAIN_TYPE = 'EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)';
const resolverKey = new Wallet(`0x${'7a'.repeat(32)}`); // a test key used only here
const oracleAddress = getAddress(`0x${'5e'.repeat(20)}`);
const chain = { chainId: 31337n, verifyingContract: oracleAddress };

const result = {
  caseId: 6,
  proposal: { answerCode: 1, confidence: 95 },
  evidenceDigest: `0x${'11'.repeat(32)}`,
  attestation: `0x${'22'.repeat(32)}`,
  modelId: 'offline-stub-v1',
  reportURI: 'resolver/out/case-6.json',
};

// The digest exactly as EventOracle.proposalDigest builds it, written out by hand.
function contractDigest(r, { chainId, verifyingContract }) {
  const abi = AbiCoder.defaultAbiCoder();
  const domainSeparator = keccak256(abi.encode(
    ['bytes32', 'bytes32', 'bytes32', 'uint256', 'address'],
    [id(DOMAIN_TYPE), id('EventOracle'), id('1'), chainId, verifyingContract],
  ));
  const structHash = keccak256(abi.encode(
    ['bytes32', 'uint256', 'uint8', 'uint8', 'bytes32', 'bytes32', 'bytes32', 'bytes32'],
    [id(TYPE), r.caseId, r.proposal.answerCode, r.proposal.confidence, r.evidenceDigest, r.attestation, id(r.modelId), id(r.reportURI)],
  ));
  return keccak256(concat(['0x1901', domainSeparator, structHash]));
}

test('the contract signs and checks the same type string', () => {
  const source = readFileSync(new URL('../../src/EventOracle.sol', import.meta.url), 'utf8');
  assert.ok(source.includes(`"${TYPE}"`), 'LLMProposal type string');
  assert.ok(source.includes(`"${DOMAIN_TYPE}"`), 'domain type string');
});

test('the digest from ethers TypedDataEncoder matches the contract formula', () => {
  const { domain, types, value } = proposalTypedData(result, chain);
  assert.equal(TypedDataEncoder.hash(domain, types, value), contractDigest(result, chain));
});

test('the typed data signature recovers to the resolver address', async () => {
  const { domain, types, value } = proposalTypedData(result, chain);
  const signature = await resolverKey.signTypedData(domain, types, value);
  assert.equal(verifyTypedData(domain, types, value, signature), resolverKey.address);
  // 65 bytes (r, s, v) with v of 27 or 28 and a low s, as the contract requires.
  const { v, s } = Signature.from(signature);
  assert.equal((signature.length - 2) / 2, 65);
  assert.ok(v === 27 || v === 28);
  assert.ok(BigInt(s) <= 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0n);
});

test('a tampered field, chain or contract no longer verifies', async () => {
  const signed = proposalTypedData(result, chain);
  const signature = await resolverKey.signTypedData(signed.domain, signed.types, signed.value);
  const tampered = [
    { ...result, caseId: 7 },
    { ...result, proposal: { ...result.proposal, answerCode: 2 } },
    { ...result, proposal: { ...result.proposal, confidence: 96 } },
    { ...result, evidenceDigest: `0x${'33'.repeat(32)}` },
    { ...result, attestation: `0x${'44'.repeat(32)}` },
    { ...result, modelId: 'other-model' },
    { ...result, reportURI: 'resolver/out/case-7.json' },
  ];
  for (const changed of tampered) {
    const { domain, types, value } = proposalTypedData(changed, chain);
    assert.notEqual(verifyTypedData(domain, types, value, signature), resolverKey.address);
  }
  for (const otherChain of [{ ...chain, chainId: 1n }, { ...chain, verifyingContract: getAddress(`0x${'6f'.repeat(20)}`) }]) {
    const { domain, types, value } = proposalTypedData(result, otherChain);
    assert.notEqual(verifyTypedData(domain, types, value, signature), resolverKey.address);
  }
});
