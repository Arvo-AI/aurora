'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { ArrowUpRight, ChevronDown, ChevronRight, ToggleRight } from 'lucide-react';
import { FilterBar } from '@/components/page/PageShell';
import { FilterPills, ListSearch } from '@/components/ui/list';
import { Switch } from '@/components/ui/switch';
import { useAuth } from '@/hooks/useAuthHooks';
import { useConnectedAccounts } from '@/hooks/useConnectedAccounts';
import { useToast } from '@/hooks/use-toast';
import { useUrlParam } from '@/hooks/useUrlParam';
import { canWrite, isAdmin } from '@/lib/roles';
import { selectCls } from './audit-controls';
import { EmptyState } from './charts';
import {
  FEATURE_LOADERS, SOURCES, isOn,
  type ChoiceFeature, type Feature, type FeatureLoader, type GroupFeature, type SwitchFeature,
} from './features-data';

const STATE_FILTERS = [
  { value: 'all', label: 'All' }, { value: 'on', label: 'On' }, { value: 'off', label: 'Off' },
] as const;
type StateFilter = typeof STATE_FILTERS[number]['value'];

/** A set of features after its request: what it returned, or that it failed. */
type Loaded = { readonly features: Feature[] } | { readonly failed: true };

interface Row {
  readonly feature: Feature;
  readonly loader: FeatureLoader;
}

/** One line: the name on the left, its control on the right. */
const ROW = 'flex min-h-10 items-center gap-3 text-sm';

/** What a row is searched by: its own words, and for a folded row the items under it. */
function searchText({ feature }: Row): string {
  const items = feature.control === 'group' ? feature.items.map((item) => item.name).join(' ') : '';
  return `${feature.name} ${feature.source} ${feature.description} ${items}`.toLowerCase();
}

/**
 * Every feature that can be turned on or off, in one place: a short group per
 * connector (once it is connected) and for Aurora itself, a name and a control
 * on each line. Each control reads and writes the same setting as the one on
 * the feature's own page, which the group's heading links to.
 */
export default function FeaturesTab() {
  const { role } = useAuth();
  const admin = isAdmin(role);
  const { toast } = useToast();
  const { providerIds, isLoading: accountsLoading, hasError: accountsFailed } = useConnectedAccounts();

  const [loaded, setLoaded] = useState<Record<string, Loaded>>({});
  // Sets of features with a change being saved: their controls wait, so two changes can't cross.
  const [saving, setSaving] = useState<ReadonlySet<string>>(new Set());
  // What a control shows from the click until the saved value has been read back.
  const [pending, setPending] = useState<Record<string, boolean | string>>({});
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());

  const [stateParam, setState] = useUrlParam('state', 'all');
  const [query, setQuery] = useUrlParam('q', '');
  const state: StateFilter = stateParam === 'on' || stateParam === 'off' ? stateParam : 'all';

  // Which connectors are connected, as last known. While that list is being re-read (or a read
  // has just failed) it comes back empty for a moment; a connector's features must not vanish
  // and reload each time that happens.
  const reported = providerIds.join(',');
  const [connected, setConnected] = useState(reported);
  useEffect(() => {
    if (reported !== '' || (!accountsLoading && !accountsFailed)) setConnected(reported);
  }, [reported, accountsLoading, accountsFailed]);
  const active = useMemo(
    () => FEATURE_LOADERS.filter((loader) => !loader.connector || connected.split(',').includes(loader.connector)),
    [connected],
  );

  // Only the latest request for a set may decide what the page shows for it.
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

  // Each set is read once when it first becomes active: a connector being added to the list must
  // not start every other set's requests over again. Changes and Retry call load() themselves.
  const started = useRef<Set<string>>(new Set());
  useEffect(() => {
    for (const loader of active) {
      if (started.current.has(loader.id)) continue;
      started.current.add(loader.id);
      void load(loader);
    }
  }, [active, load]);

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
      // Read it back either way: the page shows what is saved, not what was clicked.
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
  const settled = role !== null && (connected !== '' || !accountsLoading) && active.every((loader) => loaded[loader.id] !== undefined);

  const needle = query.trim().toLowerCase();
  const matching = needle ? all.filter((row) => searchText(row).includes(needle)) : all;
  const shown = state === 'all' ? matching : matching.filter(({ feature }) => isOn(feature) === (state === 'on'));
  // One group per source, in the order the sources first appear.
  const groups: { source: string; rows: Row[] }[] = [];
  for (const row of shown) {
    const group = groups.find((g) => g.source === row.feature.source);
    if (group) group.rows.push(row);
    else groups.push({ source: row.feature.source, rows: [row] });
  }

  const filtered = state !== 'all' || needle !== '';
  const clearFilters = () => { setState('all'); setQuery(''); };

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
      <span title={reason ?? undefined} className="flex shrink-0 items-center">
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
        className={`${selectCls} shrink-0 disabled:cursor-not-allowed disabled:opacity-60`}
      >
        {feature.options.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
      </select>
    );
  };

  const name = (feature: Feature) => (
    <span className="min-w-0 flex-1 truncate text-zinc-200" title={feature.description || undefined}>{feature.name}</span>
  );

  const renderGroup = (loader: FeatureLoader, feature: GroupFeature) => {
    const expanded = open.has(feature.id) || (needle !== '' && feature.items.some((item) => item.name.toLowerCase().includes(needle)));
    const on = feature.items.filter((item) => (typeof pending[item.id] === 'boolean' ? pending[item.id] : item.on)).length;
    const total = feature.items.length;
    return (
      <li key={feature.id}>
        <button type="button" onClick={() => toggleOpen(feature.id)} aria-expanded={expanded} className={`${ROW} w-full text-left`}>
          {name(feature)}
          <span className="flex shrink-0 items-center gap-1 text-xs tabular-nums text-zinc-400">
            {on} of {total} {total === 1 ? feature.noun[0] : feature.noun[1]}
            {expanded ? <ChevronDown className="h-3.5 w-3.5 text-zinc-600" /> : <ChevronRight className="h-3.5 w-3.5 text-zinc-600" />}
          </span>
        </button>
        {expanded && (
          <ul className="mb-2 max-h-72 overflow-y-auto overscroll-contain border-l border-zinc-800 pl-3">
            {feature.items.map((item) => (
              <li key={item.id} className="flex min-h-8 items-center gap-3 text-[13px]">
                <span className="min-w-0 flex-1 truncate text-zinc-400" title={item.name}>{item.name.split('/').pop()}</span>
                {renderSwitch(loader, item, `${feature.name}: ${item.name}`)}
              </li>
            ))}
          </ul>
        )}
      </li>
    );
  };

  const renderRow = ({ feature, loader }: Row) => {
    if (feature.control === 'group') return renderGroup(loader, feature);
    if (feature.control === 'link') {
      return (
        <li key={feature.id}>
          <Link href={feature.href} className={`${ROW} hover:text-zinc-100`}>
            {name(feature)}
            <span className="flex shrink-0 items-center gap-1 text-xs text-zinc-400">
              {feature.summary}<ChevronRight className="h-3.5 w-3.5 text-zinc-600" />
            </span>
          </Link>
        </li>
      );
    }
    return (
      <li key={feature.id} className={ROW}>
        {name(feature)}
        {feature.note && <span className="shrink-0 text-xs text-amber-400">{feature.note}</span>}
        {feature.control === 'switch'
          ? renderSwitch(loader, feature, `${feature.name} (${feature.source})`)
          : renderChoice(loader, feature)}
      </li>
    );
  };

  return (
    <div>
      <FilterBar
        filtered={filtered} onClear={clearFilters}
        end={all.length > 0 && <ListSearch value={query} onChange={setQuery} label="Search features" />}
      >
        {all.length > 0 && <FilterPills label="Show" value={state} onChange={setState} options={STATE_FILTERS} />}
      </FilterBar>

      {accountsFailed && !accountsLoading && (
        <p role="alert" className="mb-3 text-xs text-amber-400">
          Couldn&apos;t check which connectors are connected, so their features may be missing here.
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
      {all.length > 0 && groups.length === 0 && <p className="py-10 text-center text-sm text-zinc-500">No features match.</p>}

      <div className="grid grid-cols-1 items-start gap-x-12 gap-y-9 md:grid-cols-2 xl:grid-cols-3">
        {groups.map(({ source, rows }) => {
          const meta = SOURCES[source];
          return (
            <section key={source} aria-label={source}>
              <h2 className="flex items-center gap-2 border-b border-zinc-800 pb-2 text-sm font-semibold text-zinc-100">
                {meta?.icon && (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img src={meta.icon} alt="" className={`h-4 w-4 object-contain ${meta.invert ? 'dark:invert' : ''}`} />
                )}
                {source}
                {meta?.href && (
                  <Link
                    href={meta.href}
                    aria-label={`Open ${source} settings`}
                    title="Open its page"
                    className="ml-auto rounded p-0.5 text-zinc-600 transition-colors hover:bg-zinc-800/60 hover:text-zinc-300"
                  >
                    <ArrowUpRight className="h-3.5 w-3.5" />
                  </Link>
                )}
              </h2>
              <ul className="divide-y divide-zinc-800/60">{rows.map(renderRow)}</ul>
            </section>
          );
        })}
      </div>
      {all.length > 0 && !settled && <p className="py-4 text-center text-xs text-zinc-500">Loading more...</p>}
    </div>
  );
}
