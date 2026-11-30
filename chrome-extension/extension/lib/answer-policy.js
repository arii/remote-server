// ============================================================================
// LocalForm AI - Answer policy (pure logic)
// Guardrails for autofill answers. Substantive commitments (work authorization,
// sponsorship, onsite, relocation, start date, pay) and generated essays are
// never written to a form silently: they become suggestions the user accepts,
// edits or rejects. Consent boxes are never ticked by default. Generated text
// must be grounded in the supplied facts.
// ============================================================================

const COMMITMENT_RE =
  /authori[sz]ed to work|work authori[sz]ation|legally (?:able|eligible|authori)|right to work|visa|sponsor|on-?\s?site|in[- ]office|hybrid|remote|relocat|start date|available to start|earliest start|notice period|salary|compensation|expected pay|veteran|disabilit|gender|race|ethnic|criminal|background check|security clearance|citizen/i;
const CONSENT_RE = /\bagree\b|\bconsent\b|\bterms\b|privacy|acknowledg|certify|\bi (?:have read|accept)\b/i;

export function isCommitmentQuery(q) {
  return COMMITMENT_RE.test(String(q || ""));
}

export function isConsentQuery(q) {
  return CONSENT_RE.test(String(q || ""));
}

// Consent and legal acknowledgments are never filled automatically.
export function isConsentField(field) {
  return field?.semanticCategory === "legal.consent" || (field?.inputType === "checkbox" && isConsentQuery(field?.query));
}

// Facts usable as essay grounding: vault entries not marked model-inferred.
export function groundedEntries(vault) {
  return (vault || []).filter((e) => e && !(e.tags || []).some((t) => /^(inferred|ai|ai-draft|rejected)$/i.test(t)));
}

// A commitment answer is verified only by an explicit record that the USER
// confirmed this value: entry.userConfirmation = {by: "user", value, at}.
// No flag, tag, source or model output can create it; legacy entries have none.
export function isUserConfirmed(entry, query) {
  const c = entry?.userConfirmation;
  if (!c || c.by !== "user" || typeof c.at !== "string") return false;
  if (String(c.value).trim() !== String(entry.value).trim()) return false;
  // Scope: the confirmation covers only the question the user confirmed it for.
  // A missing scope, or a different question that merely matched by alias, is unverified.
  const norm1 = (x) => String(x || "").toLowerCase().replace(/\s+/g, " ").trim();
  return !!c.scope && norm1(c.scope) === norm1(query);
}

const STOP = new Set(["about", "which", "their", "there", "would", "could", "should", "these", "those", "where", "while", "being", "other", "using", "through"]);
// Light stemming so "sets"/"setting" and "controls"/"controlling" count as the same word.
const stem = (w) => (w.length > 6 ? w.replace(/(ing|ed|es|s)$/, "") : w.replace(/s$/, "")).replace(/([^aeiou])\1$/, "$1");
// Function words that carry no claim by themselves. Everything else in a first-person sentence, including
// short verbs and negations ("lost", "quit", "not", "never"), must appear in the person's own lines.
const FIRST_PERSON_FUNCTION_WORDS = new Set(["i", "am", "a", "an", "the", "and", "of", "in", "on", "at", "to", "for", "with", "my", "me", "as", "is", "are", "was", "were", "have", "has", "had", "by", "from", "that", "this", "it", "its", "also", "about", "ve", "m", "d", "ll", "s"]);
const FUNCTION_STEMS = new Set([...FIRST_PERSON_FUNCTION_WORDS].map((w) => stem(w)));
const tokens = (s) => (norm(s).match(/[a-z]+/g) || []).map(stem);
const words = (s) => (norm(s).match(/[a-z]{5,}/g) || []).filter((w) => !STOP.has(w)).map(stem);

// Keep only sentences whose content words are mostly present in one fact line.
// Returns {kept, dropped, support}. Still lexical: the result is a draft for
// review, never proof, and is never written to the page without acceptance.
const FIRST_PERSON_RE = /\b(?:I|I['\u2019](?:m|ve|d|ll)|[Mm]y|[Mm]e|[Mm]yself|[Ww]e|[Ww]e['\u2019](?:re|ve|d|ll)|[Oo]ur|[Oo]urs|[Oo]urselves|[Uu]s)\b/;

export function supportedSentences(text, factLines, { pageLines = [] } = {}) {
  const raw = factLines || [];
  // A sentence may paraphrase two adjacent lines (a page sentence and the next), so each line is
  // also tried joined with its neighbour. Unrelated lines are never joined.
  const pageSet = new Set(pageLines);
  const mk = (parts) => ({
    parts,
    w: new Set(words(parts.join(" "))),
    // words that come from the person's own (non-page) lines
    vault: new Set(words(parts.filter((x) => !pageSet.has(x)).join(" "))),
    vaultTokens: new Set(tokens(parts.filter((x) => !pageSet.has(x)).join(" ")))
  });
  const lines = raw.flatMap((l, i) => [mk([l]), ...(i + 1 < raw.length && raw[i + 1] ? [mk([l, raw[i + 1]])] : [])]);
  const kept = [];
  const dropped = [];
  const support = [];
  for (const sent of String(text || "").split(/(?<=[.!?])\s+/).map((x) => x.trim()).filter(Boolean)) {
    const ws = words(sent);
    let best = null;
    let bestScore = 0;
    // Sentences about the applicant fail closed: every substantive word must appear in the person's own
    // vault lines. A page that says "we won X" is a claim about the organization, and a model may also
    // invent words found nowhere, so partial overlap is never enough for an "I did X" claim. Organization
    // sentences are supported by page text at the 0.6 overlap.
    const aboutMe = FIRST_PERSON_RE.test(sent);
    const need = aboutMe ? 1 : 0.6;
    for (const f of lines) {
      // For these sentences only the person's own lines count toward support; page-only words do not.
      const hit = ws.filter((w) => (aboutMe ? f.vault : f.w).has(w)).length;
      const score = ws.length ? hit / ws.length : 0;
      // On a tie the smaller set of lines wins, so an unneeded line is never shown as support.
      if (score > bestScore || (score > 0 && score === bestScore && f.parts.length < best.length)) { bestScore = score; best = f.parts; }
    }
    // First-person: also every short word (verbs, negations) must be in one supporting vault line, and a
    // sentence with no content words at all is dropped, not kept.
    const shortOk = !aboutMe || (ws.length > 0 && lines.some((f) => tokens(sent).every((t) => FUNCTION_STEMS.has(t) || f.vaultTokens.has(t))));
    if (aboutMe ? shortOk && bestScore >= need : ws.length === 0 || bestScore >= need) {
      kept.push(sent);
      for (const fact of best || []) support.push({ sentence: sent, fact });
    } else dropped.push(sent);
  }
  return { kept, dropped, support };
}

const NUM_RE = /\d[\d,.]*\s?(?:%|k|m|x|\+)?/gi;
const norm = (s) => String(s || "").toLowerCase();

// A draft is grounded when it has facts to draw on and introduces no number or
// proper product name that is absent from the facts. `banned` holds strings
// that must never appear (the extension's own name, placeholder text).
export function checkGrounding(text, facts, { banned = [] } = {}) {
  const draft = String(text || "").trim();
  const base = norm(facts);
  if (!draft || /no supported answer/i.test(draft)) return { ok: false, reason: "empty" };
  if (base.replace(/\W/g, "").length < 40) return { ok: false, reason: "no-facts" };
  for (const b of banned) {
    if (b && norm(draft).includes(norm(b))) return { ok: false, reason: `banned:${b}` };
  }
  const bad = (draft.match(NUM_RE) || []).map((n) => n.trim().replace(/[.,]$/, "")).filter((n) => !base.includes(norm(n)));
  if (bad.length) return { ok: false, reason: `unsupported-numbers:${bad.join("|")}` };
  return { ok: true };
}

// Lines of the page's own text (the form page the user is on) usable as grounding for answers
// about the page or organization. Untrusted data: lexical support only, never proof.
export function pageFactLines(pageContext) {
  const text = String(pageContext?.rawTextExcerpt || "");
  return text
    .split(/(?<=[.!?])\s+/)
    .map((x) => x.trim())
    .filter((x) => x.length >= 30)
    .slice(0, 40);
}

// Suggestion record kept for the review list; provenance says where it came from.
export function makeSuggestion(field, { value, source, entry = null, reason = "", support = [], dropped = [], verified = false, provenance = "" }) {
  return {
    fieldId: field.fieldId,
    query: field.query,
    value,
    source, // "vault" | "ai-draft"
    provenance: provenance || (entry ? `Vault entry "${entry.key}"` : "Drafted by the available model (on-device or cloud, see the AI Model panel) from your vault facts"),
    entryId: entry?.id || null,
    reason,
    verified,
    support,
    dropped,
    status: "pending"
  };
}
