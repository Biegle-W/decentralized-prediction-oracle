// Tiny local endpoint behind the web app's "Request LLM proposal" button.
//
//   POST /propose   {"caseId": N}  runs the resolver for case N (evidence plan from
//                   resolver/specs/case-N.json), signs the answer with the resolver
//                   key (account 2) and sends proposeLLM. Only in the Proposal phase.
//   GET  /report/N  the decision summary from resolver/out/case-N.json
//   GET  /health    {"ok": true}
//
// Run with `npm run resolver-endpoint` (127.0.0.1:8601, or RESOLVER_ENDPOINT_PORT;
// add `-- --offline` to force offline-stub-v1). It listens on loopback only and
// answers cross-origin requests only from the local web app. It is optional: without
// it the app shows the equivalent CLI command.
import { existsSync, readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { startEvidenceApi } from './evidence-api.mjs';
import { OUT_DIR, archiveTranscript, assertPlanMatchesCase, loadOracleConfig, readCaseFromChain, resolveCase, submit } from './harness.mjs';

export const DEFAULT_RESOLVER_ENDPOINT_PORT = 8601;
const SPECS_DIR = fileURLToPath(new URL('./specs/', import.meta.url));
const DEFAULT_ORIGINS = ['http://127.0.0.1:8000', 'http://localhost:8000'];
const MAX_BODY = 1024;

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

const caseIdOf = (value) => {
  const id = Number(value);
  if (!Number.isInteger(id) || id < 1) throw new HttpError(400, 'caseId must be a positive integer');
  return id;
};

function readBody(req) {
  return new Promise((resolve, reject) => {
    let body = '';
    const onData = (chunk) => {
      body += chunk;
      if (body.length > MAX_BODY) {
        // Stop reading: keep nothing more in memory and let the 413 close the connection.
        req.off('data', onData);
        req.pause();
        body = '';
        reject(new HttpError(413, 'Request too large'));
      }
    };
    req.on('data', onData);
    req.on('end', () => resolve(body));
    req.on('error', reject);
  });
}

// Summary of a saved transcript: what the web app's LLM card shows.
function reportSummary(caseId) {
  const file = join(OUT_DIR, `case-${caseId}.json`);
  if (!existsSync(file)) throw new HttpError(404, `No transcript for case ${caseId}`);
  const t = JSON.parse(readFileSync(file, 'utf8'));
  return {
    caseId: t.caseId,
    modelId: t.modelId,
    mode: t.mode,
    fallbackReason: t.fallbackReason,
    decision: t.decision,
    proposal: t.proposal,
    evidence: t.evidence.map((item) => ({ id: item.id, via: item.via, request: item.request })),
    evidenceDigest: t.evidenceDigest,
    promptHash: t.promptHash,
    transcriptHash: t.transcriptHash,
    attestation: t.attestation,
    reportURI: t.reportURI,
    signer: t.signer ?? null,
    signature: t.signature ?? null,
  };
}

// Options: port, offline, configPath (web/config.json by default), rpcUrl, env, allowedOrigins.
export async function startResolverEndpoint({
  port = DEFAULT_RESOLVER_ENDPOINT_PORT,
  offline = false,
  configPath,
  rpcUrl,
  env = process.env,
  allowedOrigins = DEFAULT_ORIGINS,
} = {}) {
  const evidenceApi = await startEvidenceApi({ port: 0 });
  let queue = Promise.resolve(); // one proposal at a time

  async function propose(caseId) {
    const planFile = join(SPECS_DIR, `case-${caseId}.json`);
    if (!existsSync(planFile)) {
      throw new HttpError(404, `No evidence plan for case ${caseId}; run the CLI with --spec <file>`);
    }
    const plan = JSON.parse(readFileSync(planFile, 'utf8'));
    const oracle = loadOracleConfig(configPath);
    if (!oracle) throw new HttpError(503, 'web/config.json has no oracle address (run npm run demo)');
    const rpc = rpcUrl ?? oracle.rpc;
    const onChain = await readCaseFromChain(oracle, rpc, caseId);
    // The LLM runs only when the contract would accept its answer.
    if (onChain.phase !== 'Proposal') throw new HttpError(409, `Case ${caseId} is in the ${onChain.phase} phase, not Proposal`);
    try {
      assertPlanMatchesCase(plan, onChain);
    } catch (error) {
      throw new HttpError(409, error.message);
    }
    const result = await resolveCase(
      { caseId, question: onChain.question, rules: onChain.rules, evidence: plan.evidence, stub: plan.stub },
      { offline, env, evidenceApiUrl: evidenceApi.url, rpcUrl: rpc },
    );
    const tx = await submit(result, { oracle, rpcUrl: rpc });
    await archiveTranscript(result, oracle, { warn: (message) => console.error(`[resolver-endpoint] ${message}`) });
    const { transcriptFile, ...summary } = result; // the absolute path stays on this machine
    return { ...summary, tx };
  }

  const server = createServer(async (req, res) => {
    const origin = req.headers.origin;
    const headers = { 'content-type': 'application/json', 'cache-control': 'no-store' };
    if (origin && allowedOrigins.includes(origin)) {
      Object.assign(headers, {
        'access-control-allow-origin': origin,
        'access-control-allow-methods': 'GET, POST',
        'access-control-allow-headers': 'content-type',
        vary: 'origin',
      });
    }
    const send = (status, body) => {
      if (status === 413) headers.connection = 'close'; // do not read the rest of an oversized body
      res.writeHead(status, headers);
      res.end(status === 204 ? undefined : JSON.stringify(body));
    };
    try {
      if (origin && !headers['access-control-allow-origin']) throw new HttpError(403, 'Origin not allowed');
      const { pathname } = new URL(req.url, 'http://localhost');
      if (req.method === 'OPTIONS') return send(204);
      if (req.method === 'GET' && pathname === '/health') return send(200, { ok: true, offline });
      const report = pathname.match(/^\/report\/(\d+)$/);
      if (req.method === 'GET' && report) return send(200, reportSummary(caseIdOf(report[1])));
      if (req.method === 'POST' && pathname === '/propose') {
        let body;
        try {
          body = JSON.parse(await readBody(req));
        } catch (error) {
          throw error instanceof HttpError ? error : new HttpError(400, 'Body must be JSON');
        }
        const caseId = caseIdOf(body?.caseId);
        const run = queue.then(() => propose(caseId));
        queue = run.catch(() => {});
        return send(200, await run);
      }
      throw new HttpError(404, 'Not found');
    } catch (error) {
      send(error.status ?? 500, { error: error.shortMessage ?? error.message });
    }
  });

  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', resolve);
  });
  return {
    url: `http://127.0.0.1:${server.address().port}`,
    close: async () => {
      await new Promise((done) => server.close(done));
      await evidenceApi.close();
    },
  };
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const { values } = parseArgs({ options: { offline: { type: 'boolean', default: false }, port: { type: 'string' } } });
  const port = Number(values.port ?? process.env.RESOLVER_ENDPOINT_PORT ?? DEFAULT_RESOLVER_ENDPOINT_PORT);
  const endpoint = await startResolverEndpoint({ port, offline: values.offline });
  console.log(`Resolver endpoint listening on ${endpoint.url}${values.offline ? ' (offline-stub-v1)' : ''}`);
}
