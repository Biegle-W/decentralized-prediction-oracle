// Shared helpers for the resolver tests (not a test file itself).
import { randomBytes } from 'node:crypto';
import { readFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { OUT_DIR } from '../harness.mjs';

const SPECS_DIR = new URL('../specs/', import.meta.url);

// A case plan as resolve.mjs builds it, using the evidence plan's own question and rules.
export function loadCase(n) {
  const plan = JSON.parse(readFileSync(new URL(`case-${n}.json`, SPECS_DIR), 'utf8'));
  return { caseId: n, question: plan.question, rules: plan.rules, evidence: plan.evidence, stub: plan.stub };
}

// A throwaway transcript folder inside resolver/out/, so tests never overwrite demo transcripts.
export function tempOutDir() {
  const dir = join(OUT_DIR, `test-${randomBytes(6).toString('hex')}`);
  return { dir, cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}
