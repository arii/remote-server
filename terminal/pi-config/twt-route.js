import { randomUUID } from "node:crypto";
import { createServer, request } from "node:http";

const route = "route:strong";
const maxCost = "0.25";
const gatewayErrorTypes = new Set([
  "no_provider_available", "session_cap_reached", "daily_cap_reached", "client_disconnected",
]);

async function readBody(response) {
  const chunks = [];
  for await (const chunk of response) chunks.push(chunk);
  return Buffer.concat(chunks).toString("utf8");
}

async function upstreamDispatches(socketPath, traceId, status) {
  const response = await new Promise((resolve, reject) => {
    const req = request({
      socketPath,
      path: "/v1/receipts",
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: AbortSignal.timeout(5000),
    }, resolve);
    req.on("error", reject);
    req.end(JSON.stringify({ trace_ids: [traceId] }));
  });
  const body = await readBody(response);
  if (response.statusCode !== 200) throw new Error("TwT receipt request failed");
  const { receipts } = JSON.parse(body);
  const receipt = receipts?.find((row) => row.trace_id === traceId && row.http_status === status);
  const count = receipt?.upstream_attempts;
  if (!Number.isSafeInteger(count) || count < 0) throw new Error("TwT receipt has no dispatch count");
  return count;
}

async function describeFailure(socketPath, status, traceHeader, body) {
  const traceId = typeof traceHeader === "string" &&
    /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(traceHeader) ? traceHeader : undefined;
  if (!traceId) return { status, message: `TwT returned HTTP ${status} (no trace ID)` };
  let reason = "gateway failure reason unavailable";
  let terminal = false;
  try {
    const { error } = JSON.parse(body);
    if (gatewayErrorTypes.has(error?.type) && typeof error.message === "string") reason = error.message;
    if (error?.type === "no_provider_available") {
      const dispatched = error.attempts?.filter(({ called }) => called);
      if (status === 503 && reason === "No provider available. Request cost ceiling excludes all otherwise eligible models.") {
        terminal = true;
      } else if (status === 502 && dispatched?.length && dispatched.every(({ reason }) =>
        reason === "upstream HTTP 200: model called a tool not in request.tools")) {
        terminal = true;
        reason = "No provider available. The model called a tool not in request.tools.";
      }
    }
  } catch {
    reason = "gateway returned an invalid error response";
  }
  const count = await upstreamDispatches(socketPath, traceId, status).catch(() => "unknown");
  // Pi retries on bare 5xx codes anywhere in its error text, including the diagnostic.
  const diagnosticStatus = terminal ? `HTTP${status}` : `HTTP ${status}`;
  return { status: terminal ? 422 : status, message: `TwT returned ${diagnosticStatus}: ${reason} (trace ${traceId}; ${count} upstream dispatches)` };
}

function completionEvents(completion) {
  const { id, created, model, choices, usage } = completion;
  const choice = choices?.[0];
  if (!choice?.message || !choice.finish_reason) {
    throw new Error("TwT returned an incomplete completion");
  }
  const { role, content, reasoning_content, tool_calls } = choice.message;
  const delta = {
    role,
    content,
    reasoning_content,
    tool_calls: tool_calls?.map((call, index) => ({ ...call, index })),
  };
  const common = { id, created, model, object: "chat.completion.chunk" };
  const events = [
    { ...common, choices: [{ index: 0, delta, finish_reason: null }] },
    { ...common, choices: [{ index: 0, delta: {}, finish_reason: choice.finish_reason }], usage },
  ];
  return events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join("") + "data: [DONE]\n\n";
}

export default async function twtRoute(pi) {
  const socketPath = process.env.TWT_UDS;
  if (!socketPath) throw new Error("TWT_UDS is required for the Pi TwT provider");

  const token = randomUUID();
  let sessionId = `pi-${randomUUID()}`;
  pi.on("session_start", (_event, { sessionManager }) => {
    sessionId = `pi-${sessionManager.getSessionId()}`;
  });

  const server = createServer(async (incoming, outgoing) => {
    const fail = (status, message) => {
      if (outgoing.destroyed || outgoing.headersSent || outgoing.writableEnded) return;
      outgoing.writeHead(status, { "Content-Type": "application/json" });
      outgoing.end(JSON.stringify({ error: { message } }));
    };
    if (incoming.headers.authorization !== `Bearer ${token}`) return fail(401, "Invalid Pi adapter token");
    if (incoming.method !== "POST" || incoming.url !== "/v1/chat/completions") {
      return fail(404, "Unknown Pi adapter endpoint");
    }

    let body;
    try {
      const chunks = [];
      for await (const chunk of incoming) chunks.push(chunk);
      body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      if (body?.model !== route) return fail(400, "Unexpected Pi TwT model");
    } catch {
      return fail(400, "Invalid Pi completion request");
    }
    if ((body.max_completion_tokens ?? body.max_tokens) === 1) {
      return fail(400, "Context length exceeded: Pi has no output token budget left. Compact or reduce the session context before retrying.");
    }
    body.stream = false;
    delete body.stream_options;
    const payload = JSON.stringify(body);
    const upstream = request({
      socketPath,
      path: "/v1/chat/completions",
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Content-Length": Buffer.byteLength(payload),
        "X-Max-Cost-Usd": maxCost,
        "X-Session-Id": sessionId,
      },
    }, async (response) => {
      const status = response.statusCode ?? 502;
      try {
        const body = await readBody(response);
        if (status !== 200) {
          const failure = await describeFailure(socketPath, status, response.headers["x-trace-id"], body);
          return fail(failure.status, failure.message);
        }
        const events = completionEvents(JSON.parse(body));
        if (outgoing.destroyed || outgoing.writableEnded) return;
        outgoing.writeHead(200, { "Content-Type": "text/event-stream" });
        outgoing.end(events);
      } catch {
        fail(502, "TwT returned an invalid completion response");
      }
    });
    outgoing.on("close", () => {
      if (!outgoing.writableEnded) upstream.destroy();
    });
    upstream.setTimeout(120_000, () => upstream.destroy(new Error("TwT request timed out")));
    upstream.on("error", () => fail(502, "Pi could not complete the request over the TwT socket"));
    upstream.end(payload);
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  server.unref();
  pi.on("session_shutdown", () => server.close());
  pi.registerProvider("twt", {
    baseUrl: `http://127.0.0.1:${server.address().port}/v1`,
    apiKey: token,
    api: "openai-completions",
    compat: {
      supportsDeveloperRole: false,
      supportsReasoningEffort: false,
      supportsStore: false,
      maxTokensField: "max_tokens",
    },
    models: [{
      type: "chat",
      id: route,
      name: "TwT Strong",
      input: ["text"],
      reasoning: false,
      contextWindow: 32_768,
      maxTokens: 2048,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
    }],
  });
}
