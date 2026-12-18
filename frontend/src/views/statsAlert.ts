import type { ContainerStatsRow } from '../apiClient';

export function isZeroBytes(value: string | null): boolean {
  return value !== null && /^0(?:\.0+)?\s*B$/i.test(value.trim());
}

function parseBytes(value: string | null): number | null {
  const m = value?.trim().match(/^([\d.]+)\s*([KMGT]?i?B)$/i);
  if (!m) return null;
  const mult: Record<string, number> = {
    B: 1,
    KB: 1e3,
    MB: 1e6,
    GB: 1e9,
    TB: 1e12,
    KIB: 1024,
    MIB: 1024 ** 2,
    GIB: 1024 ** 3,
    TIB: 1024 ** 4,
  };
  return Number(m[1]) * (mult[m[2].toUpperCase()] ?? 1);
}

export function statsAlert(row: ContainerStatsRow): string | null {
  const alerts: string[] = [];
  if (row.cpu_pct !== null && row.cpu_pct > 100) {
    alerts.push(`CPU ${row.cpu_pct}% — over one core, saturated`);
  } else if (row.cpu_pct !== null && row.cpu_pct >= 90) {
    alerts.push(`CPU ${row.cpu_pct}% — near saturation`);
  }
  if (isZeroBytes(row.mem_used)) {
    alerts.push('RAM reported 0B — stats unavailable, not real usage');
  } else {
    const used = parseBytes(row.mem_used);
    const limit = parseBytes(row.mem_limit);
    if (used && limit && used / limit >= 0.9) {
      alerts.push(`RAM ${Math.round((used / limit) * 100)}% of limit — near saturation`);
    }
  }
  return alerts.length ? alerts.join('; ') : null;
}
