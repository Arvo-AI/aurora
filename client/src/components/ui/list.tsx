import type { ReactNode } from 'react';
import { ArrowDown, ArrowUp, ChevronsUpDown } from 'lucide-react';
import type { SortDir, SortState } from '@/hooks/useTableSort';

// The one list style for the app: an open table. A row of column names you can
// click to sort, then rows separated by hairlines. No box around the list and
// no box around each row.

/** The surface cards and panels share. Lists do not use it: they are open. */
export const SURFACE = 'rounded-xl border border-zinc-800/80 bg-zinc-900/60';

/** One row: a single line, the same height everywhere. */
export const LIST_ROW = 'flex min-h-11 items-center gap-3 px-2 text-sm';

/** Add to a row (or the link or button that fills it) that reacts to the pointer. */
export const LIST_ROW_HOVER = 'transition-colors hover:bg-zinc-800/40';

/**
 * Rows, and the header above them. Pulled 8px past the page edge on both
 * sides so the text lines up with the page title while the hover colour has
 * room around it.
 */
export function List({ header, className = '', children }: {
  readonly header?: ReactNode;
  readonly className?: string;
  readonly children: ReactNode;
}) {
  return (
    <div className={`-mx-2 ${className}`}>
      {header}
      <div className="divide-y divide-zinc-800/60 border-b border-zinc-800/60">{children}</div>
    </div>
  );
}

/** The row of column names. Its cells take the same width classes as the rows' cells. */
export function ListHeader({ children }: { readonly children: ReactNode }) {
  return (
    <div className="flex h-9 items-center gap-3 border-b border-zinc-800 px-2 text-xs font-medium text-zinc-500">
      {children}
    </div>
  );
}

/** A column name that sorts the list: first click its natural order, second the reverse, third back to the default. */
export function SortHeader({ label, sortKey, natural = 'asc', sort, onToggle, align = 'left', className = '' }: {
  readonly label: string;
  readonly sortKey: string;
  /** The order the first click gives: text reads best A to Z, times and counts biggest first. */
  readonly natural?: SortDir;
  readonly sort: SortState | null;
  readonly onToggle: (key: string, natural: SortDir) => void;
  /** Right-aligned columns put the arrow before the name, so the name stays on the column's edge. */
  readonly align?: 'left' | 'right';
  readonly className?: string;
}) {
  const active = sort?.key === sortKey;
  let Icon = ChevronsUpDown;
  if (active) Icon = sort.dir === 'asc' ? ArrowUp : ArrowDown;
  const icon = <Icon className={`h-3 w-3 shrink-0 ${active ? '' : 'opacity-0 group-hover:opacity-70'}`} />;
  let state = 'not sorted';
  if (active) state = sort.dir === 'asc' ? 'ascending' : 'descending';
  return (
    <button
      type="button"
      onClick={() => onToggle(sortKey, natural)}
      aria-label={`Sort by ${label.toLowerCase()}, ${state}`}
      className={`group inline-flex items-center gap-1 transition-colors ${
        active ? 'text-zinc-200' : 'hover:text-zinc-300'
      } ${className}`}
    >
      {align === 'right' && icon}
      {label}
      {align === 'left' && icon}
    </button>
  );
}

// For lists that are real <table>s (paged by the server, many fixed columns):
// the same open look. No box, a row of column names, hairlines between rows.
export const TABLE_WRAP = '-mx-2 overflow-x-auto';
export const TABLE = 'w-full text-sm';
export const TABLE_HEAD_ROW = 'border-b border-zinc-800 text-left text-xs font-medium text-zinc-500';
export const TH = 'h-9 px-2 font-medium whitespace-nowrap';
export const TR = 'border-b border-zinc-800/60 transition-colors hover:bg-zinc-800/40';
export const TD = 'px-2 py-2.5';

/** The title of a row followed by a quieter snippet on the same line. */
export function RowText({ title, snippet, muted = false, className = 'min-w-0 flex-1' }: {
  readonly title: ReactNode;
  readonly snippet?: ReactNode;
  readonly muted?: boolean;
  readonly className?: string;
}) {
  return (
    <p className={`truncate ${className}`}>
      <span className={`font-medium ${muted ? 'text-zinc-500' : 'text-zinc-100'}`}>{title}</span>
      {snippet ? <span className="ml-2.5 text-zinc-500">{snippet}</span> : null}
    </p>
  );
}

export interface FilterOption<T extends string> {
  readonly value: T;
  readonly label: string;
  readonly count?: number;
  /** Shown but not clickable: choosing it would show nothing. */
  readonly disabled?: boolean;
}

/** A labelled group of one-click filters; exactly one is selected. */
export function FilterPills<T extends string>({ label, options, value, onChange }: {
  readonly label?: string;
  readonly options: readonly FilterOption<T>[];
  readonly value: T;
  readonly onChange: (value: T) => void;
}) {
  return (
    <div className="flex items-center gap-1" role="group" aria-label={label}>
      {label && <span className="mr-1 text-xs text-zinc-600">{label}</span>}
      {options.map((option) => {
        const selected = option.value === value;
        // The selected option always stays clickable-looking, so it can be seen and left.
        const disabled = Boolean(option.disabled) && !selected;
        let look = 'text-zinc-500 hover:bg-zinc-800/60 hover:text-zinc-300';
        if (selected) look = 'bg-zinc-700/80 text-zinc-100';
        else if (disabled) look = 'cursor-not-allowed text-zinc-700';
        let countLook = 'text-zinc-600';
        if (selected) countLook = 'text-zinc-400';
        else if (disabled) countLook = 'text-zinc-700';
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={selected}
            disabled={disabled}
            onClick={() => onChange(option.value)}
            className={`flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors ${look}`}
          >
            {option.label}
            {option.count !== undefined && <span className={`tabular-nums ${countLook}`}>{option.count}</span>}
          </button>
        );
      })}
    </div>
  );
}

const PILL = 'flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors';
const PILL_ON = 'bg-zinc-700/80 text-zinc-100';
const PILL_OFF = 'text-zinc-500 hover:bg-zinc-800/60 hover:text-zinc-300';

/** The same pills for a filter where several values can be on at once. "All" means none is chosen. */
export function FilterToggles({ label, options, selected, onToggle, onClear }: {
  readonly label?: string;
  readonly options: readonly string[];
  readonly selected: readonly string[];
  readonly onToggle: (value: string) => void;
  readonly onClear: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1" role="group" aria-label={label}>
      {label && <span className="mr-1 text-xs text-zinc-600">{label}</span>}
      <button type="button" aria-pressed={selected.length === 0} onClick={onClear} className={`${PILL} ${selected.length === 0 ? PILL_ON : PILL_OFF}`}>
        All
      </button>
      {options.map((option) => {
        const on = selected.includes(option);
        return (
          <button key={option} type="button" aria-pressed={on} onClick={() => onToggle(option)} className={`${PILL} ${on ? PILL_ON : PILL_OFF}`}>
            {option}
          </button>
        );
      })}
    </div>
  );
}

/** "Clear" at the end of a filter row, shown while any filter is set. */
export function ClearFilters({ onClear }: { readonly onClear: () => void }) {
  return (
    <button type="button" onClick={onClear} className="text-xs text-zinc-500 transition-colors hover:text-zinc-300">
      Clear
    </button>
  );
}

/** A small search field for filtering a list by text. */
export function ListSearch({ value, onChange, label, placeholder = 'Search' }: {
  readonly value: string;
  readonly onChange: (value: string) => void;
  /** What is being searched, for screen readers. */
  readonly label: string;
  readonly placeholder?: string;
}) {
  return (
    <input
      type="search"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      maxLength={200}
      placeholder={placeholder}
      aria-label={label}
      className="h-7 w-56 rounded-md border border-zinc-700/50 bg-zinc-800/50 px-2.5 text-xs text-zinc-300 placeholder-zinc-600 focus:outline-none focus:ring-1 focus:ring-zinc-600"
    />
  );
}
