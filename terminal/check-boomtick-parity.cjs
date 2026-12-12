const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { mkdtempSync, realpathSync, rmSync, writeFileSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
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
  const ux = run('td', ['diff-ux', '--help']);
  assert.equal(ux.status, 0, ux.stderr);
  assert.match(ux.stdout, /--routes/);
  const review = run('td', ['review-issue', '--help']);
  assert.equal(review.status, 0, review.stderr);
  assert.match(review.stdout, /--max-cost-usd/);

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

  const root = mkdtempSync(join(tmpdir(), 'boomtick-parity-'));
  const client = new Client({ name: 'terminal-boomtick-parity', version: '1' });
  try {
    writeFileSync(join(root, 'project_config.json'), JSON.stringify({
      github_repo: 'arii/remote-server', vite_base_path: '/',
    }));
    writeFileSync(join(root, '.agent-context.json'), JSON.stringify({ parity: true }));
    await client.connect(new StdioClientTransport({
      command: mcp, cwd: root, env: { ...process.env, NODE_ENV: 'development' },
    }));
    const { tools } = await client.listTools();
    assert.deepEqual(tools.map(tool => tool.name).sort(), [
      'check_issue', 'diff_ux', 'issue_status', 'read_issue', 'read_pr',
      'read_repo_context', 'review_issue', 'search_context', 'start_issue',
      'submit_issue', 'validate_spec',
    ]);
    const diff = tools.find(tool => tool.name === 'diff_ux');
    assert.doesNotMatch(JSON.stringify(diff.inputSchema), /"\$(?:defs|ref)"/);
    assert.deepEqual(diff.inputSchema.required, ['baseUrl', 'headUrl', 'routes']);
    const context = await client.callTool({ name: 'read_repo_context', arguments: {} });
    assert.equal(context.isError, undefined);
    assert.equal(context.structuredContent.context.parity, true);
    console.log(`BoomTick terminal parity: ${tools.length} flat tools, strict flags, configured MCP startup and CLI dispatch`);
  } finally {
    await client.close();
    rmSync(root, { recursive: true, force: true });
  }
}

check().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
