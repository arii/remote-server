import { useEffect, useState } from 'react';
import { fetchPrDetails } from '../apiClient';
import { useMock } from './mockViews';
import type { PrRefState } from './jobsUtils';

// Debounced PR reference state behind the td relevance gates.
export function usePrRefState(pr: string, repo: string): PrRefState | null {
  const [prState, setPrState] = useState<PrRefState | null>(null);
  useEffect(() => {
    const n = pr.trim();
    setPrState(null);
    if (!/^\d+$/.test(n) || useMock()) return;
    let cancelled = false;
    const num = Number(n);
    const t = window.setTimeout(() => {
      (async () => {
        try {
          const d = await fetchPrDetails(repo, num);
          if (!cancelled) setPrState({ n: num, ci: d.ci, conflicted: d.conflicted });
        } catch {
          if (!cancelled) setPrState(null);
        }
      })();
    }, 500);
    return () => {
      cancelled = true;
      window.clearTimeout(t);
    };
  }, [pr, repo]);
  return prState;
}
