'use client';

import { useState, useCallback } from 'react';
import { Shield, ChevronLeft, ChevronRight } from 'lucide-react';
import { useQuery, jsonFetcher } from '@/lib/query';
import { FilterBar } from '@/components/page/PageShell';
import { TABLE, TABLE_HEAD_ROW, TABLE_WRAP, TD, TH, TR } from '@/components/ui/list';
import { Tag, type Tone } from '@/components/ui/tag';
import { PeriodFilter } from './audit-controls';
import { EmptyState, type Period } from './charts';

interface AuditEvent {
  id: number;
  org_id: string;
  user_id: string;
  /** Who acted, named by the server: a user id, "Aurora" or "SCIM". */
  actor?: string;
  action: string;
  resource_type: string;
  resource_id: string | null;
  detail: Record<string, unknown>;
  ip_address: string | null;
  created_at: string;
}

interface AuditResponse {
  events: AuditEvent[];
  total: number;
  page: number;
  per_page: number;
  total_pages: number;
}

const ACTION_TONES: Record<string, Tone> = {
  login: 'blue', logout: 'zinc', member_joined: 'green', incident_created: 'red', connector_added: 'sky',
  create_user: 'green', register: 'green', setup_org: 'purple', update_org: 'amber', add_member: 'green',
  remove_member: 'orange', change_password: 'yellow', update_postmortem: 'indigo', apply_fix: 'green',
  merge_alert: 'purple', export: 'sky', delete_account: 'red',
};

const ACTION_LABELS: Record<string, string> = {
  login:             'Login',
  logout:            'Logout',
  member_joined:     'Member Joined',
  incident_created:  'Incident Created',
  connector_added:   'Connector Added',
  create_user:       'User Created',
  register:          'Registered',
  setup_org:         'Org Created',
  update_org:        'Org Updated',
  add_member:        'Member Added',
  remove_member:     'Member Removed',
  change_password:   'Password Changed',
  update_postmortem: 'Postmortem Updated',
  apply_fix:         'Fix Applied',
  merge_alert:       'Alert Merged',
  export:            'Export',
  delete_account:    'Account Deleted',
};

function actionBadge(action: string) {
  return <Tag tone={ACTION_TONES[action] ?? 'zinc'}>{ACTION_LABELS[action] || action.replace(/_/g, ' ')}</Tag>;
}

function formatTimestamp(iso: string): string {
  const d = new Date(iso);
  return d.toLocaleString('en-US', {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
}

export default function AuditTab({ period, onPeriod }: Readonly<{ period: Period; onPeriod: (p: Period) => void }>) {
  const [page, setPage] = useState(1);
  const [actionFilter, setActionFilter] = useState('');
  const [resourceFilter, setResourceFilter] = useState('');

  const params = new URLSearchParams({ period, page: String(page), per_page: '30' });
  if (actionFilter) params.set('action', actionFilter);
  if (resourceFilter) params.set('resource_type', resourceFilter);

  const { data } = useQuery<AuditResponse>(
    `/api/audit-log?${params.toString()}`,
    jsonFetcher,
    { staleTime: 15_000 },
  );

  const goPage = useCallback((p: number) => {
    setPage(Math.max(1, p));
  }, []);

  return (
    <div>
        <FilterBar filtered={!!(actionFilter || resourceFilter)} onClear={() => { setActionFilter(''); setResourceFilter(''); setPage(1); }}>
          <PeriodFilter value={period} onChange={(p) => { onPeriod(p); setPage(1); }} />
          <input
            type="text"
            placeholder="Filter by action..."
            aria-label="Filter by action"
            value={actionFilter}
            onChange={(e) => { setActionFilter(e.target.value); setPage(1); }}
            className="h-7 w-40 rounded-md border border-zinc-700/50 bg-zinc-800/50 px-2.5 text-xs text-zinc-300 placeholder-zinc-600 focus:outline-none focus:ring-1 focus:ring-zinc-600"
          />
          <input
            type="text"
            placeholder="Filter by resource..."
            aria-label="Filter by resource"
            value={resourceFilter}
            onChange={(e) => { setResourceFilter(e.target.value); setPage(1); }}
            className="h-7 w-40 rounded-md border border-zinc-700/50 bg-zinc-800/50 px-2.5 text-xs text-zinc-300 placeholder-zinc-600 focus:outline-none focus:ring-1 focus:ring-zinc-600"
          />
        </FilterBar>

        {!data || data.events.length === 0 ? (
          <EmptyState
            icon={Shield}
            message="No audit events recorded"
            hint="Audit events will appear as users interact with Aurora — logins, config changes, agent invocations"
          />
        ) : (
          <>
            <div className={TABLE_WRAP}>
              <table className={TABLE}>
                <thead>
                  <tr className={TABLE_HEAD_ROW}>
                    {['Time', 'User', 'Action', 'Resource', 'Resource ID', 'IP'].map(h => <th key={h} className={TH}>{h}</th>)}
                  </tr>
                </thead>
                <tbody>
                  {data.events.map((evt, i) => (
                    <tr key={evt.id ?? `${evt.action}-${evt.created_at}-${i}`} className={TR}>
                      <td className={`${TD} whitespace-nowrap text-xs tabular-nums text-zinc-500`}>{formatTimestamp(evt.created_at)}</td>
                      <td className={`${TD} max-w-[160px] truncate text-xs font-medium text-zinc-300`}>
                        {evt.actor ?? evt.user_id}
                        {evt.detail?.via === 'scim' && typeof evt.detail?.email === 'string' && (
                          <span className="block whitespace-normal break-all font-normal text-zinc-500">{evt.detail.email}</span>
                        )}
                        {evt.user_id === 'aurora' && typeof evt.detail?.account === 'string' && (
                          <span className="block whitespace-normal break-all font-normal text-zinc-500">with the access of {evt.detail.account}</span>
                        )}
                      </td>
                      <td className={TD}>{actionBadge(evt.action)}</td>
                      <td className={`${TD} text-xs text-zinc-400`}>{evt.resource_type}</td>
                      <td className={`${TD} max-w-[140px] truncate font-mono text-xs text-zinc-500`}>{evt.resource_id || '—'}</td>
                      <td className={`${TD} text-xs tabular-nums text-zinc-500`}>{evt.ip_address || '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {/* Pagination */}
            {data.total_pages > 1 && (
              <div className="flex items-center justify-between mt-4">
                <p className="text-xs text-zinc-500">
                  {data.total} events — page {data.page} of {data.total_pages}
                </p>
                <div className="flex items-center gap-1">
                  <button
                    onClick={() => goPage(page - 1)}
                    disabled={page <= 1}
                    aria-label="Previous page"
                    className="p-1 rounded-md text-zinc-500 hover:text-zinc-300 hover:bg-zinc-800/60 disabled:opacity-30 disabled:cursor-not-allowed transition-all"
                  >
                    <ChevronLeft className="h-4 w-4" />
                  </button>
                  <button
                    onClick={() => goPage(page + 1)}
                    disabled={page >= data.total_pages}
                    aria-label="Next page"
                    className="p-1 rounded-md text-zinc-500 hover:text-zinc-300 hover:bg-zinc-800/60 disabled:opacity-30 disabled:cursor-not-allowed transition-all"
                  >
                    <ChevronRight className="h-4 w-4" />
                  </button>
                </div>
              </div>
            )}
          </>
        )}
    </div>
  );
}
