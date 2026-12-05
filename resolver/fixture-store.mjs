// Read-only access to the fictional evidence fixtures. Shared by the evidence API
// and the MCP server. Every lookup is confined to resolver/fixtures/: names must be
// plain slugs, so a request can never reach a path outside that folder.
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const FIXTURES_DIR = fileURLToPath(new URL('./fixtures/', import.meta.url));

const SLUG = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;

export class FixtureNotFound extends Error {}

function readJson(kind, name) {
  if (typeof name !== 'string' || name.length > 64 || !SLUG.test(name)) {
    throw new FixtureNotFound(`Invalid ${kind} name`);
  }
  try {
    return JSON.parse(readFileSync(join(FIXTURES_DIR, kind, `${name}.json`), 'utf8'));
  } catch (error) {
    if (error.code === 'ENOENT') throw new FixtureNotFound(`No ${kind} record for "${name}"`);
    throw error;
  }
}

// Each weather fixture holds two independent records of the same day. The evidence
// API serves the official daily report; the MCP tool serves the automatic gauge feed.
function weatherView(record, part) {
  const { station, name, date, unit, fictional } = record;
  return { fictional, station, name, date, unit, ...record[part] };
}

export const officialRainfall = (station) => weatherView(readJson('weather', station), 'officialReport');
export const gaugeRainfall = (station) => weatherView(readJson('weather', station), 'gaugeFeed');

// Same split for sports: league score sheet over HTTP, wire report over MCP.
function matchView(record, part) {
  const { match, competition, date, fictional } = record;
  return { fictional, match, competition, date, ...record[part] };
}

export const officialMatchResult = (match) => matchView(readJson('sports', match), 'officialScoreSheet');
export const wireMatchResult = (match) => matchView(readJson('sports', match), 'wireReport');

const words = (text) => new Set(String(text).toLowerCase().split(/[^a-z0-9]+/).filter(Boolean));

// Returns every news item whose topic, headline or body contains all query words,
// sorted by id so the result (and therefore the evidence digest) is deterministic.
export function searchNews(query) {
  const wanted = [...words(query)];
  if (wanted.length === 0 || wanted.length > 12) throw new FixtureNotFound('Query must have 1 to 12 words');
  const dir = join(FIXTURES_DIR, 'news');
  return readdirSync(dir)
    .filter((file) => file.endsWith('.json'))
    .sort()
    .map((file) => JSON.parse(readFileSync(join(dir, file), 'utf8')))
    .filter((item) => {
      const have = words(`${item.topic} ${item.headline} ${item.body}`);
      return wanted.every((word) => have.has(word));
    });
}
