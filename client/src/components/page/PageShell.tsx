import type { ComponentType, ReactNode } from 'react';
import Link from 'next/link';

// The frame every page shares, top to bottom: the title, the tab bar where a
// page has tabs, one bar with the filters and the search right above the list,
// then the list.

export function PageShell({ className = '', children }: { readonly className?: string; readonly children: ReactNode }) {
  return <div className={`mx-auto w-full max-w-7xl px-6 py-8 ${className}`}>{children}</div>;
}

export function PageHeader({ title, subtitle, actions }: {
  readonly title: string;
  readonly subtitle?: string;
  /** Controls that belong to the whole page, shown on the right. */
  readonly actions?: ReactNode;
}) {
  return (
    <div className="mb-6 flex items-start justify-between gap-4">
      <div className="min-w-0">
        <h1 className="text-2xl font-semibold tracking-tight text-zinc-100">{title}</h1>
        {subtitle && <p className="mt-1 text-sm text-zinc-500">{subtitle}</p>}
      </div>
      {actions && <div className="flex shrink-0 items-center gap-2">{actions}</div>}
    </div>
  );
}

/**
 * The bar right above a list: the filters on the left, and on the right Clear,
 * the search field and a page's main button if it has one.
 *
 * Nothing in the bar moves when a filter is set. The right side stays on the
 * first line at any width (when room is short the filters wrap under each other
 * instead), and Clear keeps its place while hidden, so its appearing cannot
 * push a group of filters onto the next line.
 */
export function FilterBar({ children, end, filtered = false, onClear }: {
  readonly children: ReactNode;
  readonly end?: ReactNode;
  /** A filter or the search is set: Clear is shown. */
  readonly filtered?: boolean;
  readonly onClear?: () => void;
}) {
  return (
    <div className="mb-4 flex items-start gap-x-3">
      <div className="flex min-h-7 min-w-0 flex-1 flex-wrap items-center gap-x-3 gap-y-2">{children}</div>
      <div className="flex h-7 shrink-0 items-center gap-3">
        {onClear && (
          <button
            type="button"
            onClick={onClear}
            disabled={!filtered}
            aria-hidden={!filtered}
            className={`text-xs text-zinc-500 transition-colors hover:text-zinc-300 ${filtered ? '' : 'invisible'}`}
          >
            Clear
          </button>
        )}
        {end}
      </div>
    </div>
  );
}

export interface TabItem<T extends string = string> {
  readonly id: T;
  readonly label: string;
  readonly icon?: ComponentType<{ className?: string }>;
  readonly count?: number;
  /** A tab that is its own route. Without it the tab calls `onSelect`. */
  readonly href?: string;
  /** Keeps its place but cannot be seen or used: for a tab that may still appear. */
  readonly placeholder?: boolean;
}

const TAB = 'flex items-center gap-1.5 border-b-2 -mb-px px-3 py-2 text-sm font-medium transition-colors';
const TAB_ON = 'border-zinc-100 text-zinc-100';
const TAB_OFF = 'border-transparent text-zinc-500 hover:border-zinc-700 hover:text-zinc-300';

function TabContent({ tab, showCount }: { readonly tab: TabItem; readonly showCount: boolean }) {
  const Icon = tab.icon;
  return (
    <>
      {Icon && <Icon className="h-3.5 w-3.5" />}
      {tab.label}
      {/* Takes its space before the number is known, so a count arriving does not push the next tab sideways. */}
      {showCount && (
        <span className="inline-block min-w-[2ch] text-xs font-normal text-zinc-500" style={{ fontVariantNumeric: 'tabular-nums' }}>
          {tab.count}
        </span>
      )}
    </>
  );
}

export function TabBar<T extends string>({ tabs, active, onSelect, label, counts = false }: {
  readonly tabs: readonly TabItem<T>[];
  /** Undefined while the page does not yet know which tab to open: none is marked. */
  readonly active: T | undefined;
  readonly onSelect?: (id: T) => void;
  /** What the tabs are, for screen readers. */
  readonly label: string;
  /** Every tab shows a count, and holds room for it while it loads. */
  readonly counts?: boolean;
}) {
  return (
    <nav aria-label={label} className="mb-6 flex items-center gap-1 border-b border-zinc-800/80">
      {tabs.map((tab) => {
        const on = tab.id === active;
        const className = `${TAB} ${on ? TAB_ON : TAB_OFF} ${tab.placeholder ? 'invisible' : ''}`;
        const hidden = tab.placeholder ? { 'aria-hidden': true, tabIndex: -1 } : {};
        if (tab.href) {
          return (
            <Link key={tab.id} href={tab.href} aria-current={on ? 'page' : undefined} className={className} {...hidden}>
              <TabContent tab={tab} showCount={counts} />
            </Link>
          );
        }
        return (
          <button
            key={tab.id}
            type="button"
            aria-current={on ? 'page' : undefined}
            onClick={() => onSelect?.(tab.id)}
            className={className}
            {...hidden}
          >
            <TabContent tab={tab} showCount={counts} />
          </button>
        );
      })}
    </nav>
  );
}
