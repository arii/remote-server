import populated from './attention-populated.json';
import empty from './attention-empty.json';
import type { AttentionResponse } from '../attentionTypes';

export function loadAttention(): AttentionResponse {
  const data = populated as unknown as AttentionResponse;
  // Keep the ages between items, and count them from now.
  const shift = Math.floor(Date.now() / 1000) - data.updated_at;
  return {
    updated_at: data.updated_at + shift,
    items: data.items.map((item) => ({ ...item, created_at: item.created_at + shift })),
  };
}

export function loadAttentionEmpty(): AttentionResponse {
  const data = empty as unknown as AttentionResponse;
  return { updated_at: data.updated_at, items: [] };
}
