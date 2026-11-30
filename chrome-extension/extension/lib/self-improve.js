// ============================================================================
// LocalForm AI - Gated self-improvement of the "ask" prompt guidance (pure)
// Runs the user's saved samples, proposes guidance lines from failures on a
// TRAINING split, and keeps a line only if it improves the training score AND
// does not lower the HELD-OUT score. A rejected line is never applied, so the
// previous guidance is the rollback state. Each round is reported.
// `generate(guidance, input)` and `propose({failures, history, guidance})` are
// injected: the side panel passes the real model session. `propose` sees what
// failed and every earlier round (line, decision, scores), so later rounds are
// informed by earlier outcomes. There is no template fallback: without a
// proposer the loop refuses to run. The held-out samples are reused for every
// round's decision (selection risk), and the grader is the user's own
// expectations, so this checks for no regression, not generalization.
// ============================================================================

import { scoreOutput } from "./prompt-eval.js";
import { appendGuidanceLine, looksLikePii } from "./prompt-guidance.js";
import { sanitizeGuidance } from "./prompts.js";

export const MIN_SAMPLES = 3;
export const MAX_ROUNDS = 5;

// Every third sample (index 2, 5, 8) is held out. Never used to propose lines.
export function splitCases(cases) {
  const train = [];
  const holdout = [];
  cases.forEach((c, i) => (i % 3 === 2 ? holdout : train).push(c));
  return { train, holdout };
}

async function scoreSet(cases, guidance, generate, signal) {
  const results = [];
  for (const c of cases) {
    signal?.throwIfAborted();
    const output = await generate(guidance, c.input);
    signal?.throwIfAborted();
    results.push(scoreOutput(output, c.expect));
  }
  const score = results.length ? results.reduce((a, r) => a + r.score, 0) / results.length : 1;
  return { results, score };
}

// `signal` (AbortSignal) stops the run between every model call; the caller
// passes the same signal to the model calls so an in-flight request is
// cancelled too. An aborted run throws and returns nothing, so no partial
// result can be saved afterwards.
export async function improveGuidance({ cases, guidance, generate, propose, vaultValues = [], maxRounds = MAX_ROUNDS, signal }) {
  if (typeof propose !== "function") throw new Error("No proposer available: automatic improvement needs a model to propose guidance.");
  if (cases.length < MIN_SAMPLES) {
    throw new Error(`Need at least ${MIN_SAMPLES} saved samples to keep one aside for checking; found ${cases.length}.`);
  }
  const { train, holdout } = splitCases(cases);
  let current = guidance;
  const rejected = new Set();
  const rounds = [];
  let trainRun = await scoreSet(train, current, generate, signal);
  let holdRun = await scoreSet(holdout, current, generate, signal);
  const start = { train: trainRun.score, holdout: holdRun.score };
  for (let round = 1; round <= maxRounds && trainRun.score < 1; round++) {
    const failures = trainRun.results.flatMap((r, i) => (r.failures || []).map((f) => ({ ...f, sample: train[i].input })));
    const raw = await propose({ failures, history: rounds.map(({ line, decision, reason, train: t, holdout: h, brokeSamples }) => ({ line, decision, reason, train: t, holdout: h, brokeSamples })), guidance: current });
    signal?.throwIfAborted();
    const line = sanitizeGuidance(raw);
    if (!line || looksLikePii(line, vaultValues) || rejected.has(line.toLowerCase())) break;
    const candidate = { guidance: line, promptId: "ask" };
    const next = appendGuidanceLine(current, candidate.promptId, candidate.guidance, { source: "suggestion" });
    const nextTrain = await scoreSet(train, next, generate, signal);
    const nextHold = await scoreSet(holdout, next, generate, signal);
    // Training samples this line made worse, so the next proposal can avoid
    // the same damage. Held-out inputs are never exposed to the proposer.
    const brokeSamples = train.filter((c, i) => nextTrain.results[i].score < trainRun.results[i].score).map((c) => c.input);
    const accepted = nextTrain.score > trainRun.score && nextHold.score >= holdRun.score;
    rounds.push({
      round,
      line: candidate.guidance,
      train: [trainRun.score, nextTrain.score],
      holdout: [holdRun.score, nextHold.score],
      brokeSamples,
      decision: accepted ? "accepted" : "rejected",
      reason: accepted ? "train up, held-out not lower"
        : nextTrain.score <= trainRun.score ? "no training gain" : "held-out score dropped"
    });
    if (accepted) {
      current = next;
      trainRun = nextTrain;
      holdRun = nextHold;
    } else {
      rejected.add(candidate.guidance.toLowerCase());
    }
  }
  signal?.throwIfAborted();
  return { guidance: current, rounds, start, end: { train: trainRun.score, holdout: holdRun.score } };
}
