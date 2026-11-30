'use client';

import { useEffect, useState, type ComponentType, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import Link from 'next/link';

// The frame every page shares, top to bottom: the title with the search on its
// right, the tab bar where a page has tabs, the filters right above the list,
// then the list.

const HEADER_SLOT_ID = 'page-header-slot';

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
      <div className="flex shrink-0 items-center gap-2">
        {/* Filled by whatever is below the title: see HeaderSlot. */}
        <div id={HEADER_SLOT_ID} className="flex items-center gap-2" />
        {actions}
      </div>
    </div>
  );
}

/**
 * Puts its children on the title row, at the right. For the search field and
 * main button of a tab: they belong to the tab, but sit in the same place on
 * every page.
 */
export function HeaderSlot({ children }: { readonly children: ReactNode }) {
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  useEffect(() => { setSlot(document.getElementById(HEADER_SLOT_ID)); }, []);
  return slot ? createPortal(children, slot) : null;
}

/** The row of filters right above a list. */
export function FilterBar({ children }: { readonly children: ReactNode }) {
  return <div className="mb-4 flex flex-wrap items-center gap-x-6 gap-y-2">{children}</div>;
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
