// CLI for the LLM resolver (layer 1).
//
//   node resolver/resolve.mjs --case <id> [--spec <file>] [--offline] [--rpc <url>] [--dry-run] [--config <file>]
//                             [--llm-base-url <url ending in /v1>] [--llm-model <name>]
//
// Reads the case question and rules from the chain (oracle address and ABI from
// web/config.json, or --config), runs the evidence plan file given with --spec (default
// resolver/specs/case-<id>.json), decides with any OpenAI-compatible LLM (LLM_BASE_URL,
// LLM_MODEL, optional LLM_API_KEY, LLM_TIMEOUT_MS; the flags win) or offline-stub-v1,
// writes the transcript to resolver/out/, signs the answer with the resolver key
// (account 2) and sends proposeLLM. The case must be in the Proposal phase, so the LLM
// never runs before the cutoff or after a proposal. --dry-run skips the transaction;
// without a reachable chain it falls back to the question and rules stored in the
// evidence plan. Prints one JSON object on stdout.
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { startEvidenceApi } from './evidence-api.mjs';
import { DEFAULT_EVIDENCE_API_URL, archiveTranscript, assertPlanMatchesCase, createSafeFetch, loadOracleConfig, readCaseFromChain, resolveCase, submit } from './harness.mjs';

const RESOLVER_DIR = fileURLToPath(new URL('.', import.meta.url));

const { values: args } = parseArgs({
  options: {
    case: { type: 'string' },
    spec: { type: 'string' },
    offline: { type: 'boolean', default: false },
    rpc: { type: 'string' },
    'dry-run': { type: 'boolean', default: false },
    config: { type: 'string' },
    'llm-base-url': { type: 'string' },
    'llm-model': { type: 'string' },
  },
});

const caseId = Number(args.case);
if (!Number.isInteger(caseId) || caseId < 1) {
  console.error('Usage: node resolver/resolve.mjs --case <id> [--spec <file>] [--offline] [--rpc <url>] [--dry-run] [--config <file>] [--llm-base-url <url>] [--llm-model <name>]');
  process.exit(2);
}
const dryRun = args['dry-run'];
const plan = JSON.parse(readFileSync(args.spec ?? join(RESOLVER_DIR, 'specs', `case-${caseId}.json`), 'utf8'));
const oracle = loadOracleConfig(args.config);
const rpcUrl = args.rpc ?? oracle?.rpc;
const note = (message) => console.error(`[resolver] ${message}`);

// The chain copy of the question and rules is authoritative.
let question = plan.question;
let rules = plan.rules;
let onChain = null;
try {
  if (!oracle) throw new Error('web/config.json has no oracle address (run npm run demo)');
  onChain = await readCaseFromChain(oracle, rpcUrl, caseId);
} catch (error) {
  if (!dryRun) {
    note(error.shortMessage ?? error.message);
    process.exit(1);
  }
  note(`Chain unavailable (${error.shortMessage ?? error.message}); using the question and rules from the evidence plan`);
}
if (onChain) {
  try {
    assertPlanMatchesCase(plan, onChain);
  } catch (error) {
    note(error.message);
    process.exit(1);
  }
  ({ question, rules } = onChain);
  if (onChain.phase !== 'Proposal') {
    note(`Case ${caseId} is in the ${onChain.phase} phase, not Proposal; the resolver runs only in the Proposal phase`);
    process.exit(1);
  }
}

// Use a running evidence API if there is one; otherwise start one for this run.
const evidenceApiUrl = process.env.EVIDENCE_API_URL || DEFAULT_EVIDENCE_API_URL;
let embeddedApi = null;
try {
  const health = await createSafeFetch([evidenceApiUrl])(new URL('/health', evidenceApiUrl).href, { timeoutMs: 2000 });
  if (!health.ok) throw new Error(`HTTP ${health.status}`);
} catch {
  embeddedApi = await startEvidenceApi({ port: 0 });
  note(`Evidence API not reachable at ${evidenceApiUrl}; started one on ${embeddedApi.url}`);
}

try {
  const result = await resolveCase(
    { caseId, question, rules, evidence: plan.evidence, stub: plan.stub },
    {
      offline: args.offline,
      llm: { baseUrl: args['llm-base-url'], model: args['llm-model'] },
      evidenceApiUrl: embeddedApi?.url ?? evidenceApiUrl,
      rpcUrl,
    },
  );
  if (result.fallbackReason) note(`Using ${result.modelId}: ${result.fallbackReason}`);
  const tx = dryRun ? null : await submit(result, { oracle, rpcUrl });
  if (tx) await archiveTranscript(result, oracle, { warn: note });
  console.log(JSON.stringify({ ...result, dryRun, tx }, null, 2));
} catch (error) {
  note(error.shortMessage ?? error.message);
  process.exitCode = 1;
} finally {
  await embeddedApi?.close();
}
