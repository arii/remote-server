// Briefing dedup (issue #1109.5): the server lists each failing run
// twice — once as a "Failing run:" attention line, once as a
// "- failing:" workflow line. The Failing runs section owns them
// (it carries the Investigate action); Needs attention keeps them
// only as a fallback when that section has no run data.
// Bracket-tag label derivation (issue #1109.8): cards whose title is
// blank (or a bare "Attention" chip) read back one tag from the body
// — "[CI] 2 failing: build…" titles as "CI". One tag's worth; deeper
// taxonomy stays out.
const BRACKET_TAG_RE = /^\s*\[([^\]\n]{1,24})\]/;
// Anywhere in the line (issue #1127): Review titles carry their
// type mid-string — "[slop] polish the empty state".
const ANY_BRACKET_TAG_RE = /\[([^\]\n]{1,24})\]/g;

export function extractBracketTags(text: string): string[] {
  const tags: string[] = [];
  const re = new RegExp(ANY_BRACKET_TAG_RE);
  let m: RegExpExecArray | null;
  while ((m = re.exec(text || '')) !== null) {
    const tag = (m[1] || '').trim();
    if (tag) tags.push(tag);
  }
  return tags;
}

export function deriveCardLabels(label: string, lines: string[]): string {
  if (label && label.trim() !== '' && label !== 'Attention') return label;
  for (const line of lines || []) {
    const m = BRACKET_TAG_RE.exec(line || '');
    if (m) return m[1].trim();
  }
  return label;
}

export function dedupAttentionLines(attention: string[], workflowLines: string[]): string[] {
  const hasRunSection = workflowLines.some((line) => line.trimStart().startsWith('- failing:'));
  if (!hasRunSection) return attention;
  return attention.filter((line) => !line.trimStart().startsWith('Failing run:'));
}
