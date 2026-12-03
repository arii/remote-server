"""Single-run budget gate for the Codex Responses API pilot."""

import http.client
import json
import os
import threading
import time
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


TERMINAL_EVENTS = {"response.completed", "response.incomplete", "response.failed"}
PILOT_CAP = Decimal("20")
COUNT_FIELDS = {
    "conversation",
    "input",
    "instructions",
    "model",
    "parallel_tool_calls",
    "personality",
    "previous_response_id",
    "reasoning",
    "text",
    "tool_choice",
    "tools",
    "truncation",
}


def tokens(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid token count")
    return value


class Budget:
    def __init__(
        self, model, max_output, input_rate, cached_rate, output_rate, *, spent=0
    ):
        self.model = model
        self.max_output = tokens(max_output)
        self.rates = tuple(
            Decimal(rate) for rate in (input_rate, cached_rate, output_rate)
        )
        if not self.max_output or not all(
            rate.is_finite() and rate > 0 for rate in self.rates
        ):
            raise ValueError("direct catalog limits and rates must be positive")
        if self.rates[1] > self.rates[0]:
            raise ValueError("cached input rate exceeds input rate")
        self.spent = Decimal(str(spent))
        if not self.spent.is_finite() or not 0 <= self.spent < PILOT_CAP:
            raise ValueError("invalid prior spend for the pilot")
        self.ids = set()
        self.lock = threading.Lock()
        self.unsettled = False

    def cost(self, input_tokens, cached_tokens, output_tokens):
        if cached_tokens > input_tokens:
            raise ValueError("cached count exceeds input count")
        a, b, c = self.rates
        return (
            (input_tokens - cached_tokens) * a + cached_tokens * b + output_tokens * c
        ) / 1_000_000

    def admit(self, body, input_tokens):
        limit = tokens(body.get("max_output_tokens", self.max_output))
        if not 0 < limit <= self.max_output:
            raise ValueError("invalid max_output_tokens")
        estimate = self.cost(input_tokens, 0, limit)
        if self.spent + estimate > PILOT_CAP:
            raise ValueError("request would exceed the $20 pilot cap")
        return estimate

    def settle(self, response, estimate, started):
        rid, usage = response["id"], response["usage"]
        if not isinstance(rid, str) or not rid or rid in self.ids:
            raise ValueError("invalid or duplicate response ID")
        counts = {
            "input_tokens": tokens(usage["input_tokens"]),
            "cached_input_tokens": tokens(
                usage["input_tokens_details"]["cached_tokens"]
            ),
            "output_tokens": tokens(usage["output_tokens"]),
        }
        cost = self.cost(
            counts["input_tokens"],
            counts["cached_input_tokens"],
            counts["output_tokens"],
        )
        if cost > estimate:
            raise ValueError("provider usage exceeded the request reservation")
        self.spent += cost
        self.ids.add(rid)
        emit(
            "receipt",
            response_id=rid,
            usage=counts,
            model=self.model,
            cost_usd=str(cost),
            time_window={"started": started, "ended": time.time()},
        )
        self.unsettled = False


def emit(event, **fields):
    print(json.dumps({"event": event, **fields}), flush=True)


def upstream(path, body, key):
    conn = http.client.HTTPSConnection("api.openai.com", timeout=120)
    try:
        conn.request(
            "POST",
            "/v1/responses" + path,
            json.dumps(body),
            {
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
        )
        return conn, conn.getresponse()
    except BaseException:
        conn.close()
        raise


def relay_stream(response, send, settle):
    event = []
    for line in response:
        if line.startswith(b"data:"):
            event.append(line[5:].strip())
        if not line.strip() and event:
            payload = b"\n".join(event)
            event.clear()
            if payload != b"[DONE]":
                data = json.loads(payload)
                if data.get("type") in TERMINAL_EVENTS:
                    settle(data["response"])
        send(line)


class Forwarder(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, status, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Connection", "close")
        self.end_headers()

    def fail(self, status, message):
        self.send(status, "application/json")
        self.wfile.write(json.dumps({"error": {"message": message}}).encode())

    def do_POST(self):
        if self.path != "/v1/responses":
            self.fail(404, "only /v1/responses is supported")
            return
        budget = self.server.budget
        with budget.lock:
            if budget.unsettled:
                self.fail(503, "an earlier OpenAI request has no verified receipt")
                return
            started = time.time()
            response_started = False
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 16 * 1024 * 1024:
                    raise ValueError("invalid request length")
                body = json.loads(self.rfile.read(length))
                if (
                    body["model"] != budget.model
                    or body.get("background")
                    or body.get("service_tier", "default") not in {"auto", "default"}
                ):
                    raise ValueError(
                        "request differs from the approved direct model or tier"
                    )
                if any(tool["type"] != "function" for tool in body.get("tools", [])):
                    raise ValueError("only client-side function tools are allowed")
                body["service_tier"] = "default"
                body.setdefault("max_output_tokens", budget.max_output)
                count_body = {k: v for k, v in body.items() if k in COUNT_FIELDS}
                conn, count = upstream("/input_tokens", count_body, self.server.key)
                try:
                    if count.status != 200:
                        raise ValueError(
                            f"OpenAI input token count returned HTTP {count.status}"
                        )
                    estimate = budget.admit(
                        body, tokens(json.loads(count.read())["input_tokens"])
                    )
                finally:
                    conn.close()
                emit("admitted", started=started, reservation_usd=str(estimate))
                budget.unsettled = True
                conn, response = upstream("", body, self.server.key)
                try:
                    content_type = response.getheader(
                        "Content-Type", "application/json"
                    )
                    response_started = True
                    self.send(response.status, content_type)
                    if response.status != 200:
                        emit("upstream_error", status=response.status)
                        self.wfile.write(
                            b'{"error":{"message":"OpenAI Responses request failed"}}'
                        )
                        return
                    if content_type.startswith("text/event-stream"):

                        def send(line):
                            try:
                                self.wfile.write(line)
                            except (BrokenPipeError, ConnectionResetError):
                                pass

                        relay_stream(
                            response,
                            send,
                            lambda data: budget.settle(data, estimate, started),
                        )
                    else:
                        payload = response.read()
                        budget.settle(json.loads(payload), estimate, started)
                        self.wfile.write(payload)
                finally:
                    conn.close()
                if budget.unsettled:
                    emit("unsettled", started=started)
            except (
                ValueError,
                KeyError,
                TypeError,
                OSError,
                http.client.HTTPException,
            ) as error:
                emit("error", kind=type(error).__name__, unsettled=budget.unsettled)
                if not response_started:
                    message = (
                        str(error)
                        if type(error) is ValueError
                        else "OpenAI request was not verified"
                    )
                    self.fail(400, message)


def main():
    budget = Budget(
        os.environ["PILOT_MODEL"],
        int(os.environ["PILOT_MAX_OUTPUT"]),
        os.environ["PILOT_INPUT_RATE"],
        os.environ["PILOT_CACHED_RATE"],
        os.environ["PILOT_OUTPUT_RATE"],
        spent=os.environ["PILOT_PRIOR_SPEND"],
    )
    with ThreadingHTTPServer(("0.0.0.0", 8080), Forwarder) as server:
        server.budget = budget
        server.key = os.environ["OPENAI_API_KEY"]
        emit("ready")
        server.serve_forever()


if __name__ == "__main__":
    main()
