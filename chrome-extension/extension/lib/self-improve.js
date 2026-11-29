// ============================================================================
// LocalForm AI - Gated self-improvement of the "ask" prompt guidance (pure)
// Runs the user's saved samples, proposes guidance lines from failures on a
// TRAINING split, and keeps a line only if it improves the training score AND
// does not lower the HELD-OUT score. A rejected line is never applied, so the
// previous guidance is the rollback state. Each round is reported.
// `generate(guidance, input)` is injected: the side panel passes the real
// session, so no model call happens in this module.
// ============================================================================

import { scoreOutput, suggestFromFailures } from "./prompt-eval.js";
import { appendGuidanceLine } from "./prompt-guidance.js";

export const MIN_SAMPLES = 3;
export const MAX_ROUNDS = 5;

// Every third sample (index 2, 5, 8) is held out. Never used to propose lines.
export function splitCases(cases) {
  const train = [];
  const holdout = [];
  cases.forEach((c, i) => (i % 3 === 2 ? holdout : train).push(c));
  return { train, holdout };
}

async function scoreSet(cases, guidance, generate) {
  const results = [];
  for (const c of cases) results.push(scoreOutput(await generate(guidance, c.input), c.expect));
  const score = results.length ? results.reduce((a, r) => a + r.score, 0) / results.length : 1;
  return { results, score };
}

export async function improveGuidance({ cases, guidance, generate, vaultValues = [], maxRounds = MAX_ROUNDS }) {
  if (cases.length < MIN_SAMPLES) {
    throw new Error(`Need at least ${MIN_SAMPLES} saved samples to keep one aside for checking; found ${cases.length}.`);
  }
  const { train, holdout } = splitCases(cases);
  let current = guidance;
  const rejected = new Set();
  const rounds = [];
  let trainRun = await scoreSet(train, current, generate);
  let holdRun = await scoreSet(holdout, current, generate);
  const start = { train: trainRun.score, holdout: holdRun.score };
  for (let round = 1; round <= maxRounds && trainRun.score < 1; round++) {
    const candidate = suggestFromFailures(trainRun.results, { vaultValues, guidance: current })
      .find((s) => !rejected.has(s.guidance));
    if (!candidate) break;
    const next = appendGuidanceLine(current, candidate.promptId, candidate.guidance, { source: "suggestion" });
    const nextTrain = await scoreSet(train, next, generate);
    const nextHold = await scoreSet(holdout, next, generate);
    const accepted = nextTrain.score > trainRun.score && nextHold.score >= holdRun.score;
    rounds.push({
      round,
      line: candidate.guidance,
      train: [trainRun.score, nextTrain.score],
      holdout: [holdRun.score, nextHold.score],
      decision: accepted ? "accepted" : "rejected",
      reason: accepted ? "train up, held-out not lower"
        : nextTrain.score <= trainRun.score ? "no training gain" : "held-out score dropped"
    });
    if (accepted) {
      current = next;
      trainRun = nextTrain;
      holdRun = nextHold;
    } else {
      rejected.add(candidate.guidance);
    }
  }
  return { guidance: current, rounds, start, end: { train: trainRun.score, holdout: holdRun.score } };
}
