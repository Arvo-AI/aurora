'use client';

import { useState } from 'react';
import { useSession } from 'next-auth/react';
import Link from 'next/link';
import { KeyRound } from 'lucide-react';
import { useQuery } from '@/lib/query';
import { FilterBar } from '@/components/page/PageShell';
import { FilterPills, TABLE, TABLE_HEAD_ROW, TABLE_WRAP, TD, TH, TR } from '@/components/ui/list';
import { Tag, type Tone } from '@/components/ui/tag';
import { auditFetcher, selectCls, useKeptData } from './audit-controls';
import { EmptyState } from './charts';

interface TokenActivity {
  id: number;
  name: string;
  note: string | null;
  access: 'full' | 'read_only';
  status: string;
  created_at: string | null;
  expires_at: string | null;
  owner_email: string | null;
  owner_name: string | null;
  owner_role: string | null;
  calls: number;
  errors: number;
  refused: number;
  limited: number;
  last_call_at: string | null;
}

interface TokenCall {
  id: number;
  token_id: number;
  token_name: string | null;  // null: the token has since moved to another org
  tool: string;
  outcome: 'ok' | 'error' | 'refused' | 'limited';
  duration_ms: number | null;
  called_at: string;
}

interface ActivityResponse {
  tokens: TokenActivity[];
  calls: TokenCall[];
  recent_limit: number;
}

const OUTCOMES: Record<TokenCall['outcome'], { tone: Tone; label: string }> = {
  ok: { tone: 'green', label: 'OK' },
  error: { tone: 'red', label: 'Error' },
  refused: { tone: 'amber', label: 'Refused' },
  limited: { tone: 'amber', label: 'Over limit' },
};

// Calls are kept as access history, so the page can look back as far as there is.
type TokenPeriod = '7d' | '30d' | '90d' | '1y' | 'all';
const PERIODS: { value: TokenPeriod; label: string }[] = [
  { value: '7d', label: '7d' }, { value: '30d', label: '30d' }, { value: '90d', label: '90d' },
  { value: '1y', label: '1 year' }, { value: 'all', label: 'All time' },
];

const STATUS_TONES: Record<string, Tone> = { active: 'green', paused: 'amber', expired: 'zinc', revoked: 'red' };

function when(iso: string | null): string {
  if (!iso) return '—';
  return new Date(iso).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
}

function day(iso: string | null): string {
  if (!iso) return 'Never';
  return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

function actsAs(t: TokenActivity): string {
  return t.access === 'read_only' ? 'Read-only' : `Acts as ${t.owner_role ?? 'owner'}`;
}

/** Admins only: who holds an MCP token, and what each token ran. */
export default function TokensTab() {
  // Signing in elsewhere in another tab changes who this page is for: start
  // over, so neither the cache nor the last view shows the previous org's tokens.
  const { data: session, status } = useSession();
  if (status !== 'authenticated') return <p className="py-12 text-center text-sm text-zinc-500">Loading...</p>;
  const viewer = `${session.userId ?? ''}:${session.orgId ?? ''}`;
  return <TokenActivity key={viewer} viewer={viewer} />;
}

function TokenActivity({ viewer }: Readonly<{ viewer: string }>) {
  const [period, setPeriod] = useState<TokenPeriod>('30d');
  const [tokenId, setTokenId] = useState('');
  const [outcome, setOutcome] = useState('');

  const params = new URLSearchParams({ period });
  if (tokenId) params.set('token_id', tokenId);
  if (outcome) params.set('outcome', outcome);
  // The fragment is never sent: it only keeps each account's data apart in the cache.
  const { data, error, isLoading } = useQuery<ActivityResponse>(
    `/api/mcp/tokens/activity?${params.toString()}#${encodeURIComponent(viewer)}`,
    auditFetcher,
    { staleTime: 15_000 },
  );
  const { view, refreshing } = useKeptData(data, isLoading);
  const selected = view?.tokens.find(t => String(t.id) === tokenId);

  return (
    <div>
      <FilterBar
        filtered={!!tokenId}
        onClear={() => setTokenId('')}
        end={<Link href="/settings?tab=organization&org=mcp" className="text-xs text-zinc-400 hover:text-zinc-200">Manage tokens</Link>}
      >
        <FilterPills label="Period" value={period} onChange={setPeriod} options={PERIODS} />
        <select
          aria-label="Token"
          value={tokenId}
          onChange={(e) => setTokenId(e.target.value)}
          className={selectCls}
        >
          <option value="">All tokens</option>
          {view?.tokens.map(t => <option key={t.id} value={String(t.id)}>{t.name}</option>)}
        </select>
      </FilterBar>

      {error && !view && (
        <p role="alert" className="py-12 text-center text-sm text-zinc-500">Could not load token activity: {error.message}</p>
      )}
      {!error && !view && <p className="py-12 text-center text-sm text-zinc-500">Loading...</p>}

      {view && (
        <div className={`space-y-8 ${refreshing ? 'opacity-60' : ''}`}>
          <section>
            <h3 className="mb-2 text-sm font-medium text-zinc-300">Tokens</h3>
            {view.tokens.length === 0 ? (
              <EmptyState icon={KeyRound} message="No active MCP tokens" hint="Tokens an admin generates in Settings appear here with what they run." />
            ) : (
              <div className={TABLE_WRAP}>
                <table className={TABLE}>
                  <thead>
                    <tr className={TABLE_HEAD_ROW}>
                      {['Token', 'Owner', 'Calls', 'Errors', 'Refused', 'Last used', 'Expires'].map(h => <th key={h} className={TH}>{h}</th>)}
                    </tr>
                  </thead>
                  <tbody>
                    {view.tokens.map(t => (
                      <tr key={t.id} className={TR}>
                        <td className={`${TD} max-w-[320px]`}>
                          <div className="flex items-center gap-2">
                            <span className="truncate font-medium text-zinc-200">{t.name}</span>
                            <Tag tone={STATUS_TONES[t.status] ?? 'zinc'}>{t.status}</Tag>
                            {t.limited > 0 && (
                              <span title={`Went over its limit of 120 calls a minute or 5,000 a day in ${t.limited} ${t.limited === 1 ? 'minute' : 'minutes'} of this period, and calls were turned away. Pick Over limit under Recent calls to see when.`}>
                                <Tag tone="amber">over limit</Tag>
                              </span>
                            )}
                          </div>
                          {t.note && <p className="mt-0.5 line-clamp-2 text-xs text-zinc-500" title={t.note}>{t.note}</p>}
                        </td>
                        <td className={`${TD} text-xs text-zinc-400`}>
                          <div className="max-w-[220px] truncate">{t.owner_email ?? 'No longer in this organization'}</div>
                          <div className="text-zinc-500">{actsAs(t)}</div>
                        </td>
                        <td className={`${TD} tabular-nums text-zinc-300`}>{t.calls}</td>
                        <td className={`${TD} tabular-nums ${t.errors ? 'text-red-400' : 'text-zinc-500'}`}>{t.errors}</td>
                        <td className={`${TD} tabular-nums ${t.refused ? 'text-amber-400' : 'text-zinc-500'}`}>{t.refused}</td>
                        <td className={`${TD} whitespace-nowrap text-xs tabular-nums text-zinc-500`}>{when(t.last_call_at)}</td>
                        <td className={`${TD} whitespace-nowrap text-xs tabular-nums text-zinc-500`}>{day(t.expires_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section>
            <div className="mb-1 flex items-center gap-3">
              <h3 className="text-sm font-medium text-zinc-300">
                Recent calls{selected ? ` by ${selected.name}` : ''}
              </h3>
              <select
                aria-label="Outcome"
                value={outcome}
                onChange={(e) => setOutcome(e.target.value)}
                className={selectCls}
              >
                <option value="">All outcomes</option>
                {Object.entries(OUTCOMES).map(([value, o]) => <option key={value} value={value}>{o.label}</option>)}
              </select>
            </div>
            {view.calls.length === 0 ? (
              <EmptyState message={outcome ? 'No calls with this outcome in this period' : 'No calls in this period'} hint="Calls made with a token appear here. Recording is best effort, so a call can occasionally be missing." />
            ) : (
              <>
                <p className="mb-2 text-xs text-zinc-500">
                  Error: the call failed. Refused: Aurora stopped the call before the tool ran, because the tool is not available to MCP clients, its integration is not connected, or its arguments were incomplete. Over limit: the token went over its call limit, and calls were turned away for up to a minute after this one.
                </p>
                <div className={TABLE_WRAP}>
                  <table className={TABLE}>
                    <thead>
                      <tr className={TABLE_HEAD_ROW}>
                        {['Time', 'Token', 'Tool', 'Outcome', 'Duration'].map(h => <th key={h} className={TH}>{h}</th>)}
                      </tr>
                    </thead>
                    <tbody>
                      {view.calls.map(c => (
                        <tr key={c.id} className={TR}>
                          <td className={`${TD} whitespace-nowrap text-xs tabular-nums text-zinc-500`}>{when(c.called_at)}</td>
                          <td className={`${TD} max-w-[180px] truncate text-xs text-zinc-300`}>{c.token_name ?? 'A token now in another organization'}</td>
                          <td className={`${TD} font-mono text-xs text-zinc-300`}>{c.tool}</td>
                          <td className={TD}><Tag tone={OUTCOMES[c.outcome].tone}>{OUTCOMES[c.outcome].label}</Tag></td>
                          <td className={`${TD} text-xs tabular-nums text-zinc-500`}>{c.duration_ms == null ? '—' : `${c.duration_ms} ms`}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                {view.calls.length >= view.recent_limit && (
                  <p className="mt-2 text-xs text-zinc-500">Showing the latest {view.recent_limit} calls. Pick a token or an outcome to narrow them.</p>
                )}
              </>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
