import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const overflowSocket = process.env.PI_TWT_OVERFLOW_CANARY_UDS;

test("native Pi surfaces context exhaustion without sending a one-token request to TwT", { skip: !overflowSocket }, () => {
  const agentDir = mkdtempSync(join(tmpdir(), "pi-twt-test-"));
  const since = new Date().toISOString();
  try {
    const extension = fileURLToPath(new URL("./twt-route.js", import.meta.url));
    const output = spawnSync("pi", [
      "--no-session", "--no-extensions", "--no-tools", "--extension", extension,
      "--provider", "twt", "--model", "route:strong", "--mode", "json", "-p",
      `Reply OK. Context:\n${"const row = { id: 12345, status: 'open' };\n".repeat(2800)}`,
    ], { env: { ...process.env, PI_CODING_AGENT_DIR: agentDir, TWT_UDS: overflowSocket }, encoding: "utf8", timeout: 30_000, maxBuffer: 4 * 1024 * 1024 });
    assert.ifError(output.error);
    const events = output.stdout.trim().split("\n").map((line) => JSON.parse(line));
    assert.ok(events.some(({ type, message }) => type === "message_end" &&
      message.stopReason === "error" && message.errorMessage.includes(
        "Context length exceeded: Pi has no output token budget left"
      )), "Native Pi did not surface the context-length error");
    assert.ok(!events.some(({ type }) => type === "auto_retry_start"), "Pi retried the rejected request unchanged");
    const query = new URLSearchParams({ since, until: new Date().toISOString() });
    const report = JSON.parse(execFileSync("curl", [
      "--fail", "--silent", "--show-error", "--max-time", "5", "--unix-socket", overflowSocket,
      `http://localhost/v1/observability?${query}`,
    ], { encoding: "utf8" }));
    assert.deepEqual(report.receipts, []);
    console.info("Native Pi reported context length exceeded; zero gateway requests or upstream dispatches");
  } finally {
    rmSync(agentDir, { recursive: true, force: true });
  }
});

const socket = process.env.PI_TWT_BUDGET_CANARY_UDS;

test("native Pi preserves a real TwT zero-dispatch budget rejection", { skip: !socket }, () => {
  const agentDir = mkdtempSync(join(tmpdir(), "pi-twt-test-"));
  try {
    const extension = fileURLToPath(new URL("./twt-route.js", import.meta.url));
    const output = spawnSync("pi", [
      "--no-session", "--no-extensions", "--no-tools", "--extension", extension,
      "--provider", "twt", "--model", "route:strong", "--mode", "json", "-p", "Reply OK.",
    ], { env: { ...process.env, PI_CODING_AGENT_DIR: agentDir, TWT_UDS: socket }, encoding: "utf8", timeout: 30_000 });
    assert.ifError(output.error);
    const diagnostic = /TwT returned HTTP 402: (TwT session spend cap \(\$0\)[^\n]+?) \(trace ([0-9a-f-]{36}); 0 upstream dispatches\)/.exec(output.stdout + output.stderr);
    assert.ok(diagnostic, "Native Pi did not expose the expected zero-dispatch diagnostic");
    const [, reason, traceId] = diagnostic;
    const result = JSON.parse(execFileSync("curl", [
      "--fail", "--silent", "--show-error", "--max-time", "5", "--unix-socket", socket,
      "--json", JSON.stringify({ trace_ids: [traceId] }), "http://localhost/v1/receipts",
    ], { encoding: "utf8" }));
    assert.equal(result.receipts.length, 1);
    const receipt = result.receipts[0];
    assert.equal(receipt.trace_id, traceId);
    assert.equal(receipt.http_status, 402);
    assert.equal(receipt.reason, reason);
    assert.equal(receipt.upstream_attempts, 0);
    console.info(`TwT HTTP 402; trace ${traceId}; 0 upstream dispatches`);
  } finally {
    rmSync(agentDir, { recursive: true, force: true });
  }
});

const ceilingSocket = process.env.PI_TWT_CEILING_CANARY_UDS;

test("native Pi stops after one real TwT cost-ceiling rejection", { skip: !ceilingSocket }, () => {
  const agentDir = mkdtempSync(join(tmpdir(), "pi-twt-test-"));
  const since = new Date().toISOString();
  try {
    const extension = fileURLToPath(new URL("./twt-route.js", import.meta.url));
    const output = spawnSync("pi", [
      "--no-session", "--no-extensions", "--no-tools", "--extension", extension,
      "--provider", "twt", "--model", "route:strong", "--mode", "json", "-p", "Reply OK.",
    ], { env: { ...process.env, PI_CODING_AGENT_DIR: agentDir, TWT_UDS: ceilingSocket }, encoding: "utf8", timeout: 30_000 });
    assert.ifError(output.error);
    const events = output.stdout.trim().split("\n").map((line) => JSON.parse(line));
    assert.ok(!events.some(({ type }) => type === "auto_retry_start"), "Pi retried the rejected request");
    const traceIds = new Set(output.stdout.matchAll(/TwT returned HTTP503: No provider available\. Request cost ceiling excludes all otherwise eligible models\. \(trace ([0-9a-f-]{36}); 0 upstream dispatches\)/g).map((match) => match[1]));
    assert.equal(traceIds.size, 1, "Pi did not surface exactly one ceiling trace");
    const [traceId] = traceIds;
    const query = new URLSearchParams({ since, until: new Date().toISOString() });
    const readGateway = (path, ...args) => JSON.parse(execFileSync("curl", [
      "--fail", "--silent", "--show-error", "--max-time", "5", "--unix-socket", ceilingSocket,
      ...args, `http://localhost/v1/${path}`,
    ], { encoding: "utf8" }));
    const report = readGateway(`observability?${query}`);
    assert.equal(report.receipts.length, 1);
    assert.equal(report.receipts[0].trace_id, traceId);
    const { receipts } = readGateway("receipts", "--json", JSON.stringify({ trace_ids: [traceId] }));
    assert.equal(receipts.length, 1);
    const [receipt] = receipts;
    assert.equal(receipt.http_status, 503);
    assert.equal(receipt.error_type, "no_provider_available");
    assert.equal(receipt.upstream_attempts, 0);
    console.info(`TwT HTTP 503; one gateway request; trace ${traceId}; 0 upstream dispatches`);
  } finally {
    rmSync(agentDir, { recursive: true, force: true });
  }
});
