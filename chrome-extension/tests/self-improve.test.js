import { describe, expect, it } from "vitest";
import { improveGuidance, splitCases } from "../extension/lib/self-improve.js";
import { EMPTY_GUIDANCE } from "../extension/lib/prompt-guidance.js";

// Stand-in "model": obeys only the guidance lines it is given. Not a real model.
function fakeModel(guidance, input) {
  const g = (guidance.perPrompt.ask || "").toLowerCase();
  const long = "I am an experienced engineer and I would love to work here because it is a great place with a great team doing great things for everyone.";
  if (input === "keep-long") return g.includes("under 12 words") ? "short" : "A long answer " + long;
  if (g.includes("under 12 words")) return "Experienced engineer, keen on this role.";
  return long;
}

const cases = [
  { input: "why this role", expect: { maxWords: 12 } },
  { input: "why this team", expect: { maxWords: 12 } },
  { input: "keep-long", expect: { mustContain: ["long"] } }
];

describe("improveGuidance", () => {
  it("rejects a line that fixes training samples but breaks the held-out one, then keeps a safe fix", async () => {
    expect(splitCases(cases).holdout.map((c) => c.input)).toEqual(["keep-long"]);
    const out = await improveGuidance({ cases, guidance: EMPTY_GUIDANCE, generate: async (g, i) => fakeModel(g, i), propose: async () => "Keep answers under 12 words." });
    expect(out.rounds).toHaveLength(1);
    expect(out.rounds[0]).toMatchObject({ line: "Keep answers under 12 words.", decision: "rejected", reason: "held-out score dropped" });
    expect(out.guidance.perPrompt.ask || "").not.toContain("under 12 words");
    expect(out.end.holdout).toBe(out.start.holdout);
  });
  it("accepts a line when held-out does not drop", async () => {
    const out = await improveGuidance({
      cases: [cases[0], cases[1], { input: "other", expect: { maxWords: 12 } }],
      guidance: EMPTY_GUIDANCE,
      generate: async (g, i) => fakeModel(g, i),
      propose: async () => "Keep answers under 12 words."
    });
    expect(out.rounds[0].decision).toBe("accepted");
    expect(out.end.train).toBe(1);
  });
  it("passes earlier rounds to the proposer, so a later proposal can change strategy", async () => {
    const seen = [];
    let firstRoundEntry;
    const out = await improveGuidance({
      cases, guidance: EMPTY_GUIDANCE, generate: async (g, i) => fakeModel(g, i),
      propose: async ({ history }) => { seen.push(history.length); firstRoundEntry = history[0] || firstRoundEntry; return history.length ? "Reply in one short sentence." : "Keep answers under 12 words."; }
    });
    expect(seen[0]).toBe(0);
    expect(seen[1]).toBe(1);
    expect(Array.isArray(firstRoundEntry.brokeSamples)).toBe(true);
    expect(out.rounds.map((r) => r.decision)).toEqual(["rejected", "rejected"]);
  });
  it("refuses to run without a proposer", async () => {
    await expect(improveGuidance({ cases, guidance: EMPTY_GUIDANCE, generate: async () => "" })).rejects.toThrow(/No proposer/);
  });
  it("stops on abort between model calls and returns nothing to save", async () => {
    const controller = new AbortController();
    let calls = 0;
    const run = improveGuidance({
      cases,
      guidance: EMPTY_GUIDANCE,
      signal: controller.signal,
      generate: async (g, i) => { calls += 1; if (calls === 4) controller.abort(); return fakeModel(g, i); },
      propose: async () => "Keep answers under 12 words."
    });
    await expect(run).rejects.toThrow();
    expect(calls).toBe(4);
  });
});
