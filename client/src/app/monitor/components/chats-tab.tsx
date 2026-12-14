'use client';

import { useEffect, useState } from 'react';
import { AlertTriangle, MessagesSquare } from 'lucide-react';
import { useQuery } from '@/lib/query';
import { FilterBar } from '@/components/page/PageShell';
import { FilterPills, ListSearch, TABLE, TABLE_HEAD_ROW, TABLE_WRAP, TD, TH, TR } from '@/components/ui/list';
import { EmptyState, type Period } from './charts';
import ChatTranscript, { patchCachedTranscriptVisibility } from './chat-transcript';
import { FilterError, LiveStatus, Pager, PeriodFilter, UserFilter, auditFetcher, filterErrorOf, useDebounced, useKeptData } from './audit-controls';
import { Tag } from '@/components/ui/tag';
import { CHAT_VISIBILITY_EVENT, ChatShareControl, type ChatVisibility, type ChatVisibilityEventDetail } from '@/components/chat/chat-share-control';
import {
  ISSUE_SHORT, ISSUE_STYLES, SOURCE_TONES, STATUS_STYLES, UNFILTERED_SOURCES, formatTimestamp, sourceLabel, type AuditLabels,
} from './chat-audit-shared';

interface ChatRow {
  id: string;
  title: string;
  user: { id: string | null; email: string | null; name: string | null };
  source: string;
  status: string;
  created_at: string | null;
  updated_at: string | null;
  message_count: number;
  turn_count?: number;
  visibility?: ChatVisibility;
  is_own?: boolean;
  issues: Record<string, number>;
  failed_tool_calls: number;
  match: { message_index: number; sender: 'user' | 'aurora'; text: string } | null;
}

interface ChatsResponse {
  chats: ChatRow[];
  total: number;
  search_capped?: boolean;
  page: number;
  total_pages: number;
  sources: { source: string; label: string; count: number }[];
  users: { id: string; email: string | null; name: string | null; count: number }[];
  labels: AuditLabels;
  /** "org": every chat (an admin, or an editor the org lets audit); "own": only the caller's. */
  scope?: 'org' | 'own';
}

const PER_PAGE = 25;

/**
 * The History tab: every chat in the org for those who may audit chats, and
 * only your own chats for everyone else (the backend decides). Read-only; the
 * backend redacts secrets. Your own chats can be shared from here.
 */
export default function ChatsTab({ period, onPeriod }: { period: Period; onPeriod: (p: Period) => void }) {
  const [open, setOpen] = useState<{ id: string; messageIndex: number | null } | null>(null);
  const openChat = (id: string, messageIndex: number | null) => setOpen({ id, messageIndex });

  return (
    <>
      {open && <ChatTranscript sessionId={open.id} focusMessage={open.messageIndex} onBack={() => setOpen(null)} />}
      {/* Kept mounted (hidden) while a transcript is open, so filters and page survive "back". */}
      <div className={open ? 'hidden' : ''}>
        <ChatHistoryView period={period} onPeriod={onPeriod} onOpen={openChat} />
      </div>
    </>
  );
}

/** What a screen reader is told after the list changes. */
function statusText(isLoading: boolean, filterError: string | null, failed: boolean, view: ChatsResponse | undefined): string {
  if (isLoading) return 'Loading history…';
  if (filterError) return ''; // already announced by its role=alert
  if (failed) return 'Could not load history.';
  if (!view) return '';
  return `${view.total} ${view.total === 1 ? 'chat' : 'chats'} found.`;
}

function ChatHistoryView({ period, onPeriod, onOpen }: Readonly<{
  period: Period; onPeriod: (p: Period) => void;
  onOpen: (chatId: string, messageIndex: number | null) => void;
}>) {
  const [source, setSource] = useState('');
  const [status, setStatus] = useState('');
  const [user, setUser] = useState('');
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(1);
  const q = useDebounced(search.trim(), 350);

  useEffect(() => { setPage(1); }, [period, source, status, user, q]);

  const params = new URLSearchParams({ period, page: String(page), per_page: String(PER_PAGE) });
  for (const [key, value] of Object.entries({ source, status, user, q })) {
    if (value) params.set(key, value);
  }

  const { data, error, isLoading } = useQuery<ChatsResponse>(
    `/api/monitor/chats?${params.toString()}`, auditFetcher, { staleTime: 15_000 },
  );
  const { view, refreshing } = useKeptData(data, isLoading);
  const filterError = filterErrorOf(error);
  const labels = view?.labels;
  const sources = (view?.sources ?? []).filter(x => !UNFILTERED_SOURCES.has(x.source) && (x.count > 0 || x.source === source));
  const users = (view?.users ?? []).map(u => ({ value: u.email || u.id, label: `${u.name || u.email || u.id} (${u.count})` }));
  const clear = () => { setSource(''); setStatus(''); setUser(''); setSearch(''); };

  return (
    <div>
      <FilterBar
        filtered={[source, status, user, search].some(Boolean)} onClear={clear}
        end={<ListSearch value={search} onChange={setSearch} label="Search questions and replies" />}
      >
        <FilterPills
          label="Source"
          value={source}
          onChange={setSource}
          options={[{ value: '', label: 'All' }, ...sources.map(x => ({ value: x.source, label: sourceLabel(labels, x.source), count: x.count }))]}
        />
        <FilterPills
          label="Status"
          value={status}
          onChange={setStatus}
          options={[{ value: '', label: 'Any' }, ...Object.entries(labels?.statuses ?? {}).map(([value, label]) => ({ value, label }))]}
        />
        <PeriodFilter value={period} onChange={onPeriod} />
        {view?.scope !== 'own' && <UserFilter value={user} onChange={setUser} users={users} />}
      </FilterBar>

      <FilterError message={filterError} />
      <LiveStatus text={statusText(isLoading, filterError, !!error, view)} />

      {/* A rejected filter shows only its message, not the last results as if they matched. */}
      {!filterError && (
        <ChatResults view={view} failed={!!error} isLoading={isLoading} refreshing={refreshing}
          page={page} onPage={setPage} onOpen={onOpen} />
      )}
    </div>
  );
}

/** The table, or what stands in for it: a failure, a loading placeholder, or "nothing matches". */
function ChatResults({ view, failed, isLoading, refreshing, page, onPage, onOpen }: Readonly<{
  view: ChatsResponse | undefined;
  failed: boolean;
  isLoading: boolean;
  refreshing: boolean;
  page: number;
  onPage: (page: number) => void;
  onOpen: (chatId: string, messageIndex: number | null) => void;
}>) {
  // Sharing changed here, kept until the next load brings it back from the server.
  const [shared, setShared] = useState<Record<string, ChatVisibility>>({});
  // A fresh load is the truth again.
  useEffect(() => { setShared({}); }, [view]);
  // A change made anywhere else (the transcript's settings, the chat page).
  useEffect(() => {
    const onChange = (e: Event) => {
      const d = (e as CustomEvent<ChatVisibilityEventDetail>).detail;
      if (!d) return;
      setShared(prev => ({ ...prev, [d.sessionId]: d.visibility }));
      patchCachedTranscriptVisibility(d.sessionId, d.visibility);
    };
    window.addEventListener(CHAT_VISIBILITY_EVENT, onChange);
    return () => window.removeEventListener(CHAT_VISIBILITY_EVENT, onChange);
  }, []);
  const ownOnly = view?.scope === 'own';
  if (failed && !view) {
    return <EmptyState icon={AlertTriangle} message="Could not load history" hint="Only organization admins can view all chats." />;
  }
  const capNote = view?.search_capped ? 'Search covers the 1,000 most recent matching chats; narrow the filters to reach older ones.' : '';
  if (!view || view.chats.length === 0) {
    if (isLoading) return <div className="h-40 animate-pulse bg-zinc-800/30 rounded-lg" />;
    return <EmptyState icon={MessagesSquare} message="No chats match these filters" hint={capNote || undefined} />;
  }
  return (
    <>
      <div className={`${TABLE_WRAP} transition-opacity ${refreshing ? 'opacity-60' : ''}`} aria-busy={refreshing}>
        <table className={`${TABLE} min-w-[900px]`}>
          <thead>
            <tr className={TABLE_HEAD_ROW}>
              {['Chat', ...(ownOnly ? [] : ['User']), 'Source', 'Status', 'Issues', 'Started', 'Updated'].map(h => (
                <th key={h} className={TH}>{h}</th>
              ))}
              <th className={`${TH} text-right`}>Msgs</th>
              <th className={TH}><span className="sr-only">Sharing</span></th>
            </tr>
          </thead>
          <tbody>
            {view.chats.map(c => (
              <ChatRowView key={c.id} chat={{ ...c, visibility: shared[c.id] ?? c.visibility }} labels={view.labels}
                showUser={!ownOnly}
                onShared={v => setShared(prev => ({ ...prev, [c.id]: v }))}
                onOpen={() => onOpen(c.id, c.match?.message_index ?? null)} />
            ))}
          </tbody>
        </table>
      </div>
      {capNote && <p className="text-[11px] text-zinc-500 mt-2">{capNote}</p>}
      <Pager total={view.total} page={page} totalPages={view.total_pages}
        noun={['chat', 'chats']} onPage={onPage} />
    </>
  );
}

function ChatRowView({ chat: c, labels, showUser, onShared, onOpen }: {
  chat: ChatRow; labels: AuditLabels; showUser: boolean;
  onShared: (visibility: ChatVisibility) => void; onOpen: () => void;
}) {
  const issueEntries = Object.entries(c.issues);
  const otherFailures = c.failed_tool_calls - issueEntries.reduce((n, [, v]) => n + v, 0);
  const cell = `${TD} text-xs text-zinc-500 whitespace-nowrap tabular-nums`;
  return (
    <tr
      onClick={onOpen}
      onKeyDown={e => {
        // Only keys pressed on the row itself; a focused control inside keeps its own behaviour.
        if (e.target !== e.currentTarget) return;
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onOpen(); }
      }}
      tabIndex={0}
      className={`${TR} cursor-pointer align-top focus:outline-none focus-visible:bg-zinc-800/40`}
    >
      <td className={`${TD} max-w-[420px]`}>
        <div className="truncate text-sm font-medium text-zinc-100" title={c.title}>{c.title}</div>
        {c.match && (
          <div className="text-xs text-zinc-500 mt-1 line-clamp-2 break-words">
            <span className="text-zinc-400">{c.match.sender === 'user' ? 'User' : 'Aurora'}: </span>{c.match.text}
          </div>
        )}
      </td>
      {showUser && (
        <td className={`${TD} max-w-[160px] truncate text-xs text-zinc-400`} title={c.user.email ?? undefined}>
          {c.user.name || c.user.email || '—'}
        </td>
      )}
      <td className={TD}>
        <Tag tone={SOURCE_TONES[c.source] ?? 'zinc'}>{sourceLabel(labels, c.source)}</Tag>
      </td>
      <td className={`${TD} text-xs whitespace-nowrap ${STATUS_STYLES[c.status]}`}>{labels.statuses[c.status] ?? c.status}</td>
      <td className={TD}>
        <div className="flex flex-wrap gap-1">
          {issueEntries.map(([cat, n]) => (
            <span key={cat} title={labels.issues[cat]}
              className={`px-1.5 py-0.5 rounded text-[11px] font-medium whitespace-nowrap ${ISSUE_STYLES[cat]?.badge}`}>
              {ISSUE_SHORT[cat] ?? cat} · {n}
            </span>
          ))}
          {otherFailures > 0 && (
            <span className="px-1.5 py-0.5 rounded text-[11px] text-zinc-400 bg-zinc-800/60 whitespace-nowrap">{otherFailures} failed</span>
          )}
          {!issueEntries.length && otherFailures <= 0 && <span className="text-xs text-zinc-600">—</span>}
        </div>
      </td>
      <td className={cell}>{formatTimestamp(c.created_at)}</td>
      <td className={cell}>{formatTimestamp(c.updated_at)}</td>
      <td className={`${cell} text-right`}>{c.turn_count ?? c.message_count}</td>
      {/* Your own chats can be shared from here; a click on the control never opens the row. */}
      <td className={TD} onClick={e => e.stopPropagation()} onKeyDown={e => e.stopPropagation()}>
        {c.is_own && (
          <ChatShareControl sessionId={c.id} visibility={c.visibility ?? 'private'} canShare
            onVisibilityChange={(_id, v) => onShared(v)} />
        )}
      </td>
    </tr>
  );
}
