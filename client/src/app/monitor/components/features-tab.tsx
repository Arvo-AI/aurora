'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { ArrowUpRight, ChevronDown, ChevronRight, ToggleRight } from 'lucide-react';
import { FilterBar } from '@/components/page/PageShell';
import { FilterPills, List, ListHeader, ListSearch, LIST_ROW, LIST_ROW_HOVER, RowText, SortHeader } from '@/components/ui/list';
import { Switch } from '@/components/ui/switch';
import { useAuth } from '@/hooks/useAuthHooks';
import { useConnectedAccounts } from '@/hooks/useConnectedAccounts';
import { useToast } from '@/hooks/use-toast';
import { sortRows, useTableSort } from '@/hooks/useTableSort';
import { useUrlParam } from '@/hooks/useUrlParam';
import { canWrite, isAdmin } from '@/lib/roles';
import { selectCls } from './audit-controls';
import { EmptyState } from './charts';
import {
  FEATURE_LOADERS, KINDS, KIND_LABELS, isOn,
  type ChoiceFeature, type Feature, type FeatureLoader, type GroupFeature, type Kind, type SwitchFeature,
} from './features-data';

/** Column widths: the header row and the rows use the same ones. */
const COL = {
  name: 'min-w-0 flex-1',
  source: 'w-32 shrink-0 truncate',
  kind: 'hidden w-24 shrink-0 md:block',
  state: 'flex w-48 shrink-0 items-center justify-end',
  end: 'flex w-7 shrink-0 justify-center',
} as const;

const KIND_FILTERS = ['all', ...KINDS] as const;
type KindFilter = typeof KIND_FILTERS[number];
const STATE_FILTERS = [
  { value: 'all', label: 'All' }, { value: 'on', label: 'On' }, { value: 'off', label: 'Off' },
] as const;
type StateFilter = typeof STATE_FILTERS[number]['value'];

/** A group of features after its request: what it returned, or that it failed. */
type Loaded = { readonly features: Feature[] } | { readonly failed: true };

interface Row {
  readonly feature: Feature;
  readonly loader: FeatureLoader;
}

/** What a row is searched by: its own words, and for a folded row the items under it. */
function searchText({ feature }: Row): string {
  const items = feature.control === 'group' ? feature.items.map((item) => item.name).join(' ') : '';
  return `${feature.name} ${feature.source} ${KIND_LABELS[feature.kind]} ${feature.description} ${items}`.toLowerCase();
}

const stateRank = (feature: Feature): number => {
  const on = isOn(feature);
  if (on === null) return -1;
  return on ? 1 : 0;
};

/**
 * Every feature that can be turned on or off, in one list. A connector's
 * features are here once it is connected. Each control reads and writes the
 * same setting as the one on the feature's own page.
 */
export default function FeaturesTab() {
  const { role } = useAuth();
  const admin = isAdmin(role);
  const { toast } = useToast();
  const { providerIds, isLoading: accountsLoading, hasError: accountsFailed } = useConnectedAccounts();

  const [loaded, setLoaded] = useState<Record<string, Loaded>>({});
  // Groups with a change being saved: their controls wait, so two changes can't cross.
  const [saving, setSaving] = useState<ReadonlySet<string>>(new Set());
  // What a control shows from the click until the saved value has been read back.
  const [pending, setPending] = useState<Record<string, boolean | string>>({});
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());

  const [kindParam, setKind] = useUrlParam('kind', 'all');
  const [stateParam, setState] = useUrlParam('state', 'all');
  const [query, setQuery] = useUrlParam('q', '');
  const { sort, toggle } = useTableSort();
  const kind: KindFilter = (KIND_FILTERS as readonly string[]).includes(kindParam) ? kindParam as KindFilter : 'all';
  const state: StateFilter = stateParam === 'on' || stateParam === 'off' ? stateParam : 'all';

  const connected = providerIds.join(',');
  const active = useMemo(
    () => FEATURE_LOADERS.filter((loader) =>
      (!loader.connector || connected.split(',').includes(loader.connector)) && (!loader.adminOnly || admin)),
    [connected, admin],
  );

  // Only the latest request for a group may set what the list shows for it.
  const latest = useRef<Record<string, number>>({});
  const load = useCallback(async (loader: FeatureLoader) => {
    const turn = (latest.current[loader.id] ?? 0) + 1;
    latest.current[loader.id] = turn;
    let result: Loaded;
    try {
      let features: Feature[];
      try {
        features = await loader.load();
      } catch {
        // One more try: a single dropped request should not blank a connector's features.
        await new Promise((resolve) => { setTimeout(resolve, 700); });
        features = await loader.load();
      }
      result = { features };
    } catch {
      result = { failed: true };
    }
    if (latest.current[loader.id] !== turn) return;
    setLoaded((prev) => ({ ...prev, [loader.id]: result }));
  }, []);

  useEffect(() => {
    // The role decides which groups exist: wait for it, so an admin's are not missed.
    if (role === null) return;
    active.forEach((loader) => { void load(loader); });
  }, [active, load, role]);

  const change = async (loader: FeatureLoader, feature: Feature, value: boolean | string, save: () => Promise<void>) => {
    setPending((prev) => ({ ...prev, [feature.id]: value }));
    setSaving((prev) => new Set(prev).add(loader.id));
    try {
      await save();
    } catch (error) {
      toast({
        variant: 'destructive',
        title: `Couldn't change "${feature.name}"`,
        description: error instanceof Error && error.message ? error.message : undefined,
      });
    } finally {
      // Read it back either way: the list shows what is saved, not what was clicked.
      await load(loader);
      setPending((prev) => {
        const next = { ...prev };
        delete next[feature.id];
        return next;
      });
      setSaving((prev) => {
        const next = new Set(prev);
        next.delete(loader.id);
        return next;
      });
    }
  };

  const lockReason = (feature: Feature): string | null => {
    if (feature.locked) return feature.locked;
    if (feature.need === 'admin' && !admin) return 'Only an admin can change this.';
    if (feature.need === 'editor' && !canWrite(role)) return 'Only editors and admins can change this.';
    return null;
  };

  const all: Row[] = active.flatMap((loader) => {
    const result = loaded[loader.id];
    return result && 'features' in result ? result.features.map((feature) => ({ feature, loader })) : [];
  });
  const failed = active.filter((loader) => { const result = loaded[loader.id]; return result !== undefined && 'failed' in result; });
  const settled = role !== null && !accountsLoading && active.every((loader) => loaded[loader.id] !== undefined);

  const needle = query.trim().toLowerCase();
  const matching = needle ? all.filter((row) => searchText(row).includes(needle)) : all;
  const inState = state === 'all' ? matching : matching.filter(({ feature }) => isOn(feature) === (state === 'on'));
  const countOf = (value: Kind) => inState.filter(({ feature }) => feature.kind === value).length;
  const shown = kind === 'all' ? inState : inState.filter(({ feature }) => feature.kind === kind);
  // No sort chosen: by what the feature is about, in the order of the filters.
  const rows = sortRows(
    sort ? shown : [...shown].sort((a, b) => KINDS.indexOf(a.feature.kind) - KINDS.indexOf(b.feature.kind)),
    sort,
    {
      name: ({ feature }) => feature.name,
      source: ({ feature }) => feature.source,
      kind: ({ feature }) => KINDS.indexOf(feature.kind),
      state: ({ feature }) => stateRank(feature),
    },
  );

  const filtered = kind !== 'all' || state !== 'all' || needle !== '';
  const clearFilters = () => { setKind('all'); setState('all'); setQuery(''); };

  const toggleOpen = (id: string) => setOpen((prev) => {
    const next = new Set(prev);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });

  const renderSwitch = (loader: FeatureLoader, feature: SwitchFeature, label: string) => {
    const reason = lockReason(feature);
    const shownOn = typeof pending[feature.id] === 'boolean' ? pending[feature.id] as boolean : feature.on;
    return (
      <span title={reason ?? undefined} className="flex items-center">
        <Switch
          checked={shownOn}
          disabled={reason !== null || saving.has(loader.id)}
          onCheckedChange={(on) => { void change(loader, feature, on, () => feature.set(on)); }}
          aria-label={label}
        />
      </span>
    );
  };

  const renderChoice = (loader: FeatureLoader, feature: ChoiceFeature) => {
    const reason = lockReason(feature);
    const shownValue = typeof pending[feature.id] === 'string' ? pending[feature.id] as string : feature.value;
    return (
      <select
        value={shownValue}
        disabled={reason !== null || saving.has(loader.id)}
        title={reason ?? undefined}
        aria-label={`${feature.name} (${feature.source})`}
        onChange={(event) => {
          const value = event.target.value;
          void change(loader, feature, value, () => feature.set(value));
        }}
        className={`${selectCls} disabled:cursor-not-allowed disabled:opacity-60`}
      >
        {feature.options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    );
  };

  const pageLink = (feature: Feature) => (
    <span className={COL.end}>
      {feature.href && (
        <Link
          href={feature.href}
          aria-label={`Open the page that has ${feature.name}`}
          title="Open its page"
          className="rounded p-1 text-zinc-600 transition-colors hover:bg-zinc-800/60 hover:text-zinc-300"
        >
          <ArrowUpRight className="h-3.5 w-3.5" />
        </Link>
      )}
    </span>
  );

  const cells = (feature: Feature) => (
    <>
      <span className={COL.name} title={feature.description}>
        <RowText className="block" title={feature.name} snippet={feature.description || undefined} />
      </span>
      <span className={`${COL.source} text-xs text-zinc-400`}>{feature.source}</span>
      <span className={`${COL.kind} text-xs text-zinc-500`}>{KIND_LABELS[feature.kind]}</span>
    </>
  );

  const renderGroup = (loader: FeatureLoader, feature: GroupFeature) => {
    const expanded = open.has(feature.id) || (needle !== '' && feature.items.some((item) => item.name.toLowerCase().includes(needle)));
    const on = feature.items.filter((item) => (typeof pending[item.id] === 'boolean' ? pending[item.id] : item.on)).length;
    const total = feature.items.length;
    return (
      <div key={feature.id}>
        <div className={`${LIST_ROW} ${LIST_ROW_HOVER}`}>
          <button
            type="button"
            onClick={() => toggleOpen(feature.id)}
            aria-expanded={expanded}
            className="flex min-w-0 flex-1 items-center gap-3 self-stretch text-left"
          >
            {cells(feature)}
            <span className={`${COL.state} gap-1.5 text-xs tabular-nums text-zinc-400`}>
              {on} of {total} {total === 1 ? feature.noun[0] : feature.noun[1]}
              {expanded ? <ChevronDown className="h-3.5 w-3.5 text-zinc-600" /> : <ChevronRight className="h-3.5 w-3.5 text-zinc-600" />}
            </span>
          </button>
          {pageLink(feature)}
        </div>
        {expanded && (
          <ul className="border-t border-zinc-800/60 pb-1">
            {feature.items.map((item) => (
              <li key={item.id} className="flex min-h-9 items-center gap-3 px-2 pl-6 text-sm">
                <span className="min-w-0 flex-1 truncate text-zinc-300">{item.name}</span>
                <span className={COL.state}>{renderSwitch(loader, item, `${feature.name}: ${item.name}`)}</span>
                <span className={COL.end} />
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  };

  const renderRow = ({ feature, loader }: Row) => {
    if (feature.control === 'group') return renderGroup(loader, feature);
    if (feature.control === 'link') {
      return (
        <Link key={feature.id} href={feature.href} className={`${LIST_ROW} ${LIST_ROW_HOVER}`}>
          {cells(feature)}
          <span className={`${COL.state} text-xs text-zinc-400`}>{feature.summary}</span>
          <span className={COL.end}><ChevronRight className="h-4 w-4 text-zinc-600" /></span>
        </Link>
      );
    }
    return (
      <div key={feature.id} className={`${LIST_ROW} ${LIST_ROW_HOVER}`}>
        {cells(feature)}
        <span className={COL.state}>
          {feature.control === 'switch'
            ? renderSwitch(loader, feature, `${feature.name} (${feature.source})`)
            : renderChoice(loader, feature)}
        </span>
        {pageLink(feature)}
      </div>
    );
  };

  return (
    <div>
      <FilterBar
        filtered={filtered} onClear={clearFilters}
        end={all.length > 0 && <ListSearch value={query} onChange={setQuery} label="Search features" />}
      >
        {all.length > 0 && (
          <>
            <FilterPills
              label="Does"
              value={kind}
              onChange={setKind}
              options={KIND_FILTERS.map((value) => {
                const count = value === 'all' ? inState.length : countOf(value);
                // A kind with nothing in it is not a choice: it would only show an empty list.
                return { value, label: value === 'all' ? 'All' : KIND_LABELS[value], count, disabled: value !== 'all' && count === 0 };
              })}
            />
            <FilterPills label="State" value={state} onChange={setState} options={STATE_FILTERS} />
          </>
        )}
      </FilterBar>

      {accountsFailed && !accountsLoading && (
        <p role="alert" className="mb-3 text-xs text-amber-400">
          Couldn&apos;t check which connectors are connected, so their features may be missing from this list.
        </p>
      )}
      {failed.map((loader) => (
        <p key={loader.id} role="alert" className="mb-3 flex items-center gap-2 text-xs text-amber-400">
          Couldn&apos;t load the {loader.source} features.
          <button type="button" onClick={() => { void load(loader); }} className="underline hover:text-amber-300">Retry</button>
        </p>
      ))}

      {all.length === 0 && (
        settled
          ? failed.length === 0 && <EmptyState icon={ToggleRight} message="No features to show" hint="Features appear here as connectors are connected." />
          : <div className="py-12 text-center text-sm text-zinc-500">Loading...</div>
      )}

      {all.length > 0 && (
        <List
          header={
            <ListHeader>
              <span className={COL.name}><SortHeader label="Feature" sortKey="name" sort={sort} onToggle={toggle} /></span>
              <span className={COL.source}><SortHeader label="Source" sortKey="source" sort={sort} onToggle={toggle} /></span>
              <span className={COL.kind}><SortHeader label="Does" sortKey="kind" sort={sort} onToggle={toggle} /></span>
              <span className={COL.state}><SortHeader label="State" sortKey="state" natural="desc" align="right" sort={sort} onToggle={toggle} /></span>
              <span className={COL.end} />
            </ListHeader>
          }
        >
          {rows.map(renderRow)}
          {rows.length === 0 && <p className="py-10 text-center text-sm text-zinc-500">No features match these filters.</p>}
          {!settled && <p className="py-3 text-center text-xs text-zinc-500">Loading more...</p>}
        </List>
      )}
    </div>
  );
}
