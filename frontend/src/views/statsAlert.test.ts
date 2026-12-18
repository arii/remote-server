import { describe, expect, it } from 'vitest';
import type { ContainerStatsRow } from '../apiClient';
import { statsAlert } from './statsAlert';

function row(over: Partial<ContainerStatsRow>): ContainerStatsRow {
  return {
    name: 'remote-api-1',
    service: 'api',
    state: 'running',
    health: '',
    cpu_pct: 2.5,
    mem_used: '1.2GiB',
    mem_limit: '7.81GiB',
    ...over,
  };
}

describe('statsAlert', () => {
  it('flags CPU over one core as saturated without clamping', () => {
    expect(statsAlert(row({ cpu_pct: 101 }))).toContain('CPU 101% — over one core, saturated');
  });

  it('flags RAM 0B as unavailable stats', () => {
    expect(statsAlert(row({ mem_used: '0B' }))).toContain('RAM reported 0B — stats unavailable');
  });

  it('flags RAM near its limit', () => {
    expect(statsAlert(row({ mem_used: '7.5GiB' }))).toContain('near saturation');
  });

  it('stays quiet for normal rows', () => {
    expect(statsAlert(row({}))).toBeNull();
  });
});
