const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { realpathSync } = require('node:fs');
const { createRequire } = require('node:module');

const mcp = '/usr/local/bin/boomtick-mcp';
const fromMcp = createRequire(realpathSync(mcp));
const { Client } = fromMcp('@modelcontextprotocol/sdk/client/index.js');
const { StdioClientTransport } = fromMcp('@modelcontextprotocol/sdk/client/stdio.js');

function run(command, args, input = '') {
  const result = spawnSync(command, args, { input, encoding: 'utf8', timeout: 10_000 });
  if (result.error) throw result.error;
  return result;
}

async function check() {
  const ux = run('td', ['ux', 'diff', '--help']);
  assert.equal(ux.status, 0, ux.stderr);
  assert.match(ux.stdout, /--viewports/);
  const review = run('td', ['ai', 'review', '--help']);
  assert.equal(review.status, 0, review.stderr);
  assert.match(review.stdout, /--quote-only/);

  const cliUnknown = run('td', ['--unknown']);
  assert.equal(cliUnknown.status, 2);
  assert.match(cliUnknown.stderr, /No such option.*--unknown/);
  const mcpUnknown = run(mcp, ['--review', '--quote-only']);
  assert.equal(mcpUnknown.status, 1);
  assert.match(mcpUnknown.stderr, /Unsupported boomtick-mcp arguments/);
  assert.equal(mcpUnknown.stdout, '');

  const quote = run(mcp, ['--quote-review'], '{}');
  assert.equal(quote.status, 1);
  assert.equal(JSON.parse(quote.stdout).status, 'error');
  assert.match(JSON.parse(quote.stdout).error, /sessionId/);

  const client = new Client({ name: 'terminal-boomtick-parity', version: '1' });
  try {
    await client.connect(new StdioClientTransport({ command: mcp }));
    const { tools } = await client.listTools();
    const diff = tools.find(tool => tool.name === 'td_ux_diff');
    assert.ok(diff, 'td_ux_diff missing from MCP tools/list');
    const schema = JSON.stringify(diff.inputSchema);
    assert.doesNotMatch(schema, /"\$(?:defs|ref)"/);
    assert.ok(tools.length >= 13, 'MCP registry contains fewer than 13 tools');
    console.log(`BoomTick terminal parity: ${tools.length} tools, flat td_ux_diff schema, strict flags and quote-only entry point`);
  } finally {
    await client.close();
  }
}

check().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
