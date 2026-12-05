import assert from 'node:assert/strict';
import { test } from 'node:test';
import { ANSWER_CODE, ESCALATION_THRESHOLD, proposalFor } from '../harness.mjs';

test('the escalation threshold is 70', () => {
  assert.equal(ESCALATION_THRESHOLD, 70);
});

test('confidence below 70 is proposed as Unresolved (escalated)', () => {
  for (const answer of ['YES', 'NO']) {
    assert.deepEqual(proposalFor({ answer, confidence: 69 }), { answer: 'UNRESOLVED', answerCode: ANSWER_CODE.UNRESOLVED, confidence: 69, escalated: true });
    assert.equal(proposalFor({ answer, confidence: 0 }).escalated, true);
  }
});

test('confidence of 70 or more keeps the LLM answer', () => {
  assert.deepEqual(proposalFor({ answer: 'YES', confidence: 70 }), { answer: 'YES', answerCode: 1, confidence: 70, escalated: false });
  assert.deepEqual(proposalFor({ answer: 'NO', confidence: 100 }), { answer: 'NO', answerCode: 2, confidence: 100, escalated: false });
});

test('an UNRESOLVED answer always escalates, whatever its confidence', () => {
  assert.deepEqual(proposalFor({ answer: 'UNRESOLVED', confidence: 99 }), { answer: 'UNRESOLVED', answerCode: 0, confidence: 99, escalated: true });
});

test('answer codes match EventOracle.Answer { Unresolved, Yes, No }', () => {
  assert.deepEqual(ANSWER_CODE, { UNRESOLVED: 0, YES: 1, NO: 2 });
});
