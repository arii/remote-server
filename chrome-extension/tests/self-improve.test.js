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
    const out = await improveGuidance({ cases, guidance: EMPTY_GUIDANCE, generate: async (g, i) => fakeModel(g, i) });
    expect(out.rounds).toHaveLength(1);
    expect(out.rounds[0]).toMatchObject({ line: "Keep answers under 12 words.", decision: "rejected", reason: "held-out score dropped" });
    expect(out.guidance.perPrompt.ask || "").not.toContain("under 12 words");
    expect(out.end.holdout).toBe(out.start.holdout);
  });
  it("accepts a line when held-out does not drop", async () => {
    const out = await improveGuidance({
      cases: [cases[0], cases[1], { input: "other", expect: { maxWords: 12 } }],
      guidance: EMPTY_GUIDANCE,
      generate: async (g, i) => fakeModel(g, i)
    });
    expect(out.rounds[0].decision).toBe("accepted");
    expect(out.end.train).toBe(1);
  });
  it("fails loudly with too few samples", async () => {
    await expect(improveGuidance({ cases: cases.slice(0, 2), guidance: EMPTY_GUIDANCE, generate: async () => "" })).rejects.toThrow(/at least 3/);
  });
});
