// Read-only HTTP evidence API over the fictional fixtures.
//   GET /weather/:station  -> official daily station report
//   GET /sports/:match     -> official league score sheet
//   GET /health            -> { ok: true }
// Run standalone with `npm run evidence-api` (127.0.0.1:8600, or EVIDENCE_API_PORT).
import { createServer } from 'node:http';
import { pathToFileURL } from 'node:url';
import { FixtureNotFound, officialMatchResult, officialRainfall } from './fixture-store.mjs';

export const DEFAULT_EVIDENCE_API_PORT = 8600;

const routes = [
  [/^\/weather\/([^/]+)$/, officialRainfall],
  [/^\/sports\/([^/]+)$/, officialMatchResult],
  [/^\/health$/, () => ({ ok: true })],
];

function send(res, status, body) {
  res.writeHead(status, { 'content-type': 'application/json', 'cache-control': 'no-store' });
  res.end(JSON.stringify(body));
}

function handle(req, res) {
  if (req.method !== 'GET') return send(res, 405, { error: 'Read-only API: GET only' });
  const { pathname } = new URL(req.url, 'http://localhost');
  for (const [pattern, read] of routes) {
    const match = pathname.match(pattern);
    if (!match) continue;
    try {
      return send(res, 200, read(match[1] && decodeURIComponent(match[1])));
    } catch (error) {
      if (error instanceof FixtureNotFound || error instanceof URIError) return send(res, 404, { error: error.message });
      return send(res, 500, { error: 'Fixture read failed' });
    }
  }
  return send(res, 404, { error: 'Not found' });
}

// Starts the API on 127.0.0.1. Pass port 0 for an ephemeral port (tests).
export function startEvidenceApi({ port = DEFAULT_EVIDENCE_API_PORT, host = '127.0.0.1' } = {}) {
  const server = createServer(handle);
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, host, () => {
      const { port: bound } = server.address();
      resolve({
        url: `http://${host}:${bound}`,
        close: () => new Promise((done) => server.close(done)),
      });
    });
  });
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
  const port = Number(process.env.EVIDENCE_API_PORT ?? DEFAULT_EVIDENCE_API_PORT);
  const api = await startEvidenceApi({ port });
  console.log(`Evidence API (fictional fixtures, read-only) listening on ${api.url}`);
}
