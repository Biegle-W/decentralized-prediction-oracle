// MCP stdio server exposing the evidence tools to the resolver harness.
// The harness launches it inside the Node permission sandbox (see harness.mjs,
// mcpLaunchArgs): file reads only for the fixtures, this server's own code and the
// few packages it loads (MCP SDK, zod and their runtime dependencies); no file
// writes, no child processes, no network.
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { z } from 'zod';
import { FixtureNotFound, gaugeRainfall, searchNews, wireMatchResult } from './fixture-store.mjs';

const slug = z.string().regex(/^[a-z0-9]+(?:-[a-z0-9]+)*$/).max(64);

// Wraps a fixture lookup as an MCP tool result: JSON text, or an isError result.
function tool(read) {
  return async (args) => {
    try {
      return { content: [{ type: 'text', text: JSON.stringify(read(args)) }] };
    } catch (error) {
      if (!(error instanceof FixtureNotFound)) throw error;
      return { isError: true, content: [{ type: 'text', text: error.message }] };
    }
  };
}

const server = new McpServer({ name: 'event-evidence', version: '1.0.0' });

server.registerTool(
  'station_rainfall',
  {
    description: 'Daily rainfall total (mm) from a weather station\'s automatic gauge feed. Fictional data.',
    inputSchema: { station: slug.describe('Station slug, e.g. station-west') },
  },
  tool(({ station }) => gaugeRainfall(station)),
);

server.registerTool(
  'match_result',
  {
    description: 'Final score of a match from the sports wire report. Fictional data.',
    inputSchema: { match: slug.describe('Match slug, e.g. final-cedar-birch') },
  },
  tool(({ match }) => wireMatchResult(match)),
);

server.registerTool(
  'news_search',
  {
    description: 'News articles and official statements containing every word of the query. Fictional data.',
    inputSchema: { query: z.string().min(1).max(200).describe('Keywords, e.g. "Northern Corridor ceasefire"') },
  },
  tool(({ query }) => searchNews(query)),
);

await server.connect(new StdioServerTransport());
