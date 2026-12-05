// MCP tool round-trips through a real stdio client, against the server running in
// the Node permission sandbox, plus a check of what that sandbox allows.
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { mkdirSync } from 'node:fs';
import { createServer } from 'node:http';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { callMcpTool, mcpLaunchArgs, mcpSandboxFlags, openMcpClient } from '../harness.mjs';
import { tempOutDir } from './support.mjs';

const execFileAsync = promisify(execFile);

let client;
before(async () => {
  client = await openMcpClient();
});
after(() => client.close());

test('the server is launched with the permission model on', () => {
  const args = mcpLaunchArgs();
  assert.equal(args[0], '--permission');
  assert.ok(args.some((arg) => arg.startsWith('--allow-fs-read=') && arg.endsWith('fixtures/')));
  assert.ok(!args.some((arg) => /^--allow-(fs-write|child-process|net|worker|addons)/.test(arg)));
});

test('the server lists exactly the three evidence tools', async () => {
  const { tools } = await client.listTools();
  assert.deepEqual(tools.map((t) => t.name).sort(), ['match_result', 'news_search', 'station_rainfall']);
});

test('station_rainfall returns the gauge feed', async () => {
  const data = await callMcpTool(client, 'station_rainfall', { station: 'station-west' });
  assert.equal(data.rainfallMm, 31);
  assert.equal(data.fictional, true);
  assert.equal((await callMcpTool(client, 'station_rainfall', { station: 'station-north' })).rainfallMm, 29);
});

test('match_result returns the wire report', async () => {
  const data = await callMcpTool(client, 'match_result', { match: 'final-cedar-birch' });
  assert.deepEqual([data.home, data.away], [{ team: 'Cedar', score: 3 }, { team: 'Birch', score: 1 }]);
});

test('news_search returns every matching item, sorted by id', async () => {
  const items = await callMcpTool(client, 'news_search', { query: 'Northern Corridor ceasefire' });
  assert.deepEqual(items.map((i) => i.id), ['ceasefire-ledger', 'ceasefire-ministry', 'ceasefire-wire']);
  assert.deepEqual(await callMcpTool(client, 'news_search', { query: 'volcano' }), []);
});

test('path traversal and unknown names are rejected', async () => {
  await assert.rejects(callMcpTool(client, 'station_rainfall', { station: '../../package' }), /failed|validation|Invalid/i);
  await assert.rejects(callMcpTool(client, 'station_rainfall', { station: 'station-nowhere' }), /No weather record/);
});

test('the sandbox blocks reads outside the fixtures and the server\'s own code, writes, child processes and network', async () => {
  const listener = createServer((req, res) => res.end('reachable'));
  await new Promise((done) => listener.listen(0, '127.0.0.1', done));
  const out = tempOutDir();
  mkdirSync(out.dir, { recursive: true });
  const paths = {
    fixture: fileURLToPath(new URL('../fixtures/weather/station-west.json', import.meta.url)),
    repoFile: fileURLToPath(new URL('../../package.json', import.meta.url)),
    resolverFile: fileURLToPath(new URL('../harness.mjs', import.meta.url)),
    otherPackage: fileURLToPath(new URL('../../node_modules/express/package.json', import.meta.url)),
    writeTarget: join(out.dir, 'probe.txt'),
    url: `http://127.0.0.1:${listener.address().port}/`,
  };
  const probe = `
    import { readFileSync, writeFileSync } from 'node:fs';
    import { execSync } from 'node:child_process';
    const p = ${JSON.stringify(paths)};
    const attempt = async (fn) => { try { await fn(); return 'allowed'; } catch (e) { return e.code ?? e.cause?.code ?? e.message; } };
    console.log(JSON.stringify({
      fixture: await attempt(() => readFileSync(p.fixture)),
      repoFile: await attempt(() => readFileSync(p.repoFile)),
      resolverFile: await attempt(() => readFileSync(p.resolverFile)),
      otherPackage: await attempt(() => readFileSync(p.otherPackage)),
      write: await attempt(() => writeFileSync(p.writeTarget, 'x')),
      child: await attempt(() => execSync('true')),
      net: await attempt(() => fetch(p.url)),
    }));`;
  // Async spawn: the listener lives in this process and must keep serving meanwhile.
  const run = async (flags) => JSON.parse((await execFileAsync(process.execPath, [...flags, '--input-type=module', '-e', probe])).stdout);
  try {
    const unsandboxed = await run([]);
    assert.deepEqual(unsandboxed, {
      fixture: 'allowed', repoFile: 'allowed', resolverFile: 'allowed', otherPackage: 'allowed', write: 'allowed', child: 'allowed', net: 'allowed',
    }, 'the probe works without the sandbox');
    const sandboxed = await run(mcpSandboxFlags());
    assert.deepEqual(sandboxed, {
      fixture: 'allowed',
      repoFile: 'ERR_ACCESS_DENIED',
      resolverFile: 'ERR_ACCESS_DENIED', // other resolver code, e.g. the harness
      otherPackage: 'ERR_ACCESS_DENIED', // only the packages the server loads are readable
      write: 'ERR_ACCESS_DENIED',
      child: 'ERR_ACCESS_DENIED',
      net: 'ERR_ACCESS_DENIED',
    });
  } finally {
    listener.close();
    out.cleanup();
  }
});
