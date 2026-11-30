'use client';

import { useUrlParam } from '@/hooks/useUrlParam';

export type SortDir = 'asc' | 'desc';
export interface SortState { readonly key: string; readonly dir: SortDir }

/**
 * Which column a list is sorted by, kept in the URL (?sort=severity:desc) so a
 * sorted list can be linked to. `null` means the list's own default order.
 */
export function useTableSort(param = 'sort'): {
  sort: SortState | null;
  toggle: (key: string, natural: SortDir) => void;
} {
  const [raw, setRaw] = useUrlParam(param, '');
  const [key, dir] = raw.split(':');
  const sort: SortState | null = key && (dir === 'asc' || dir === 'desc') ? { key, dir } : null;
  // First click: the column's natural order. Second: the reverse. Third: back to the default.
  const toggle = (next: string, natural: SortDir) => {
    if (sort?.key !== next) setRaw(`${next}:${natural}`);
    else if (sort.dir === natural) setRaw(`${next}:${natural === 'asc' ? 'desc' : 'asc'}`);
    else setRaw('');
  };
  return { sort, toggle };
}

/** Sort a copy of `rows` by the active column; rows that tie keep their order. */
export function sortRows<T>(
  rows: readonly T[],
  sort: SortState | null,
  values: Record<string, (row: T) => string | number>,
): T[] {
  if (!sort) return [...rows];
  // The column name comes from the URL. It is only ever compared with the names of
  // the columns this list declares, never used to look one up: ?sort=__proto__ or
  // ?sort=constructor matches no column, and the list keeps its default order.
  for (const [name, value] of Object.entries(values)) {
    if (name !== sort.key) continue;
    const sign = sort.dir === 'asc' ? 1 : -1;
    return [...rows].sort((a, b) => {
      const x = value(a);
      const y = value(b);
      if (typeof x === 'number' && typeof y === 'number') return (x - y) * sign;
      return String(x).localeCompare(String(y), undefined, { sensitivity: 'base', numeric: true }) * sign;
    });
  }
  return [...rows];
}
