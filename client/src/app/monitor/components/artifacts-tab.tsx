'use client';

import { useState, useEffect } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import {
  BookOpen, Plus, ArrowLeft, Save, X, Trash2, History, Eye, Edit2, RotateCcw, Loader2, ChevronRight, Upload,
} from 'lucide-react';
import { useQuery, jsonFetcher, queryClient } from '@/lib/query';
import { postmortemMarkdownComponents } from '@/lib/markdown-components';
import { formatTimeAgo } from '@/lib/utils/time-format';
import { FilterBar } from '@/components/page/PageShell';
import { FilterPills, List, ListHeader, ListSearch, LIST_ROW, LIST_ROW_HOVER, RowText, SortHeader } from '@/components/ui/list';
import { Tag, type Tone } from '@/components/ui/tag';
import { sortRows, useTableSort } from '@/hooks/useTableSort';
import { PersonalMemoryCard } from '@/components/PersonalMemoryCard';
import { useCanEditMemory } from '@/hooks/useCanEditMemory';
import { useMemoryUpload } from '@/hooks/useMemoryUpload';
import { useUrlParam } from '@/hooks/useUrlParam';
import { CATEGORY_META, MEMORY_CATEGORIES, type MemoryCategory, type MemoryEntry } from '@/lib/memory-constants';
import { ChartPanel, EmptyState } from './charts';
import {
  artifactsService,
  type ArtifactSummary,
  type ArtifactData,
  type ArtifactVersion,
  type ArtifactVersionDetail,
  type ArtifactEditor,
} from '@/lib/services/artifacts';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function EditorBadge({ who }: Readonly<{ who: ArtifactEditor }>) {
  const isUser = who === 'user';
  return (
    <span
      className={`px-1.5 py-0.5 rounded text-[10px] font-medium ${
        isUser ? 'bg-emerald-500/10 text-emerald-400' : 'bg-blue-500/10 text-blue-400'
      }`}
    >
      {isUser ? 'You' : 'Agent'}
    </span>
  );
}

function ArtifactMarkdown({ content }: Readonly<{ content: string }>) {
  return (
    <div className="prose dark:prose-invert prose-sm max-w-none">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={postmortemMarkdownComponents}>
        {content}
      </ReactMarkdown>
    </div>
  );
}

function VersionContent({ loading, version }: Readonly<{
  loading: boolean;
  version: ArtifactVersionDetail | null | undefined;
}>) {
  if (loading) {
    return (
      <div className="flex items-center justify-center py-4 text-zinc-500">
        <Loader2 className="h-4 w-4 animate-spin" />
      </div>
    );
  }
  if (version == null) {
    return <p className="text-xs text-zinc-500">Couldn&apos;t load this version&apos;s content.</p>;
  }
  if (version.content.trim() === '') {
    return <p className="text-xs text-zinc-500 italic">This version is empty.</p>;
  }
  return <ArtifactMarkdown content={version.content} />;
}

// ---------------------------------------------------------------------------
// List view
// ---------------------------------------------------------------------------

// Memory and artifacts are one store: every memory entry is an artifact with a
// category, and the artifacts the system maintains by itself are the entries in
// the "artifact" category. So this is one list, and the tag says which kind a
// row is.

const CATEGORY_TONES: Record<MemoryCategory, Tone> = {
  artifact: 'zinc', context: 'purple', runbook: 'blue', infrastructure: 'green', learned: 'yellow', postmortem: 'red',
};

const CATEGORY_FILTERS = ['all', ...MEMORY_CATEGORIES] as const;
type CategoryFilter = typeof CATEGORY_FILTERS[number];

const BAR_BUTTON = 'flex h-7 items-center gap-1.5 rounded-md border border-zinc-700/50 bg-zinc-800 px-2.5 text-xs font-medium text-zinc-300 transition-colors hover:bg-zinc-700/80 hover:text-zinc-100';

/** Column widths: the header row and the rows use the same ones. */
const COL = {
  name: 'min-w-0 flex-1',
  category: 'w-28 shrink-0',
  version: 'hidden w-16 shrink-0 text-right md:block',
  editor: 'hidden w-24 shrink-0 lg:block',
  updated: 'w-24 shrink-0 text-right',
  end: 'flex w-7 shrink-0 justify-center',
} as const;

interface MemoryRow {
  id: string;
  title: string;
  description: string | null;
  category: MemoryCategory | null;
  version: number | null;
  editor: string;
  updatedAt: string | null;
}

export default function ArtifactsTab() {
  const { data, isLoading, mutate, error } = useQuery<{ artifacts: ArtifactSummary[] }>(
    '/api/artifacts', jsonFetcher, { staleTime: 15_000 },
  );
  // The same records, read for what the artifacts list does not carry: category and description.
  const { data: memory, mutate: mutateMemory } = useQuery<{ entries: MemoryEntry[] }>(
    '/api/proxy/memory/entries', jsonFetcher, { staleTime: 15_000 },
  );
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  const canEdit = useCanEditMemory() === true;
  const upload = useMemoryUpload(() => { void mutate(); void mutateMemory(); });

  const [categoryParam, setCategory] = useUrlParam('category', 'all');
  const [query, setQuery] = useUrlParam('q', '');
  const { sort, toggle } = useTableSort();

  const artifacts = data?.artifacts ?? [];
  // Only trust an empty list once the query has actually succeeded — otherwise a
  // failed fetch would read as "no artifacts" and let the create flow's
  // title-collision guard pass with an empty existingTitles set.
  const loadFailed = !!error && !data;
  // Refetch both lists; a failed refetch keeps what is shown and is retried by the query itself.
  const refresh = () => { void mutate(); void mutateMemory(); };

  if (creating) {
    return (
      <ArtifactCreate
        existingTitles={artifacts.map((a) => a.title)}
        onBack={() => setCreating(false)}
        onCreated={(id) => { setCreating(false); refresh(); setSelectedId(id); }}
      />
    );
  }

  if (selectedId) {
    return (
      <ArtifactDetail
        id={selectedId}
        onBack={() => { setSelectedId(null); refresh(); }}
        onDeleted={() => { setSelectedId(null); refresh(); }}
      />
    );
  }

  // No data + an error: show an explicit failure (and withhold the create flow,
  // whose overwrite guard would be unsafe without the real title list).
  if (loadFailed) {
    return (
      <div className="space-y-6">
        <PersonalMemoryCard />
        <EmptyState icon={BookOpen} message="Couldn't load memory" hint="Something went wrong fetching it. Refresh to try again." />
      </div>
    );
  }

  // One row per record, joined by id. A record only one of the two lists returns is still shown.
  const entries = new Map((memory?.entries ?? []).map((e) => [e.id, e]));
  const all: MemoryRow[] = artifacts.map((a) => {
    const entry = entries.get(a.id);
    entries.delete(a.id);
    return {
      id: a.id,
      title: a.title,
      description: entry?.description ?? null,
      category: entry?.category ?? null,
      version: a.version,
      editor: a.lastEditedBy === 'user' ? (entry?.last_edited_by_name || 'You') : 'Agent',
      updatedAt: a.updatedAt,
    };
  });
  for (const e of entries.values()) {
    all.push({
      id: e.id, title: e.title, description: e.description, category: e.category, version: null,
      editor: e.last_edited_by === 'agent' ? 'Agent' : (e.last_edited_by_name || e.last_edited_by || '—'),
      updatedAt: e.updated_at,
    });
  }

  const category = (CATEGORY_FILTERS as readonly string[]).includes(categoryParam) ? (categoryParam as CategoryFilter) : 'all';
  const words = query.trim().toLowerCase();
  // Search narrows the list; the category counts are counts of what is left.
  const matching = all.filter((r) => !words || `${r.title} ${r.description ?? ''} ${r.category ?? ''}`.toLowerCase().includes(words));
  const countOf = (c: MemoryCategory) => matching.filter((r) => r.category === c).length;
  const shown = matching.filter((r) => category === 'all' || r.category === category);
  // No sort chosen: the order the server sends, most recently updated first.
  const rows = sortRows(shown, sort, {
    name: (r) => r.title,
    category: (r) => (r.category ? CATEGORY_META[r.category].label : ''),
    version: (r) => r.version ?? 0,
    editor: (r) => r.editor,
    updated: (r) => (r.updatedAt ? new Date(r.updatedAt).getTime() : 0),
  });
  const filtered = category !== 'all' || query !== '';
  const clearFilters = () => { setCategory('all'); setQuery(''); };

  const emptyState = isLoading
    ? <div className="py-12 text-center text-sm text-zinc-500">Loading...</div>
    : (
      <EmptyState
        icon={BookOpen}
        message="Nothing in memory yet"
        hint="Aurora keeps what it learns here: context, runbooks, infrastructure notes, postmortems and the documents it maintains across runs."
      />
    );

  return (
    <div>
      {/* A person's own notes, above the organization's memory: the two are separate stores. */}
      <div className="mb-6">
        <PersonalMemoryCard />
      </div>
      <h2 className="mb-2 text-sm font-medium text-zinc-400">Organization memory</h2>
      <FilterBar
        filtered={filtered} onClear={clearFilters}
        end={
          <>
            {all.length > 0 && <ListSearch value={query} onChange={setQuery} label="Search memory" />}
            {/* For the people who may edit the organization's memory. */}
            {canEdit && (
              <>
                <input {...upload.inputProps} aria-label="Upload files to memory" />
                <button onClick={upload.open} disabled={upload.isUploading} className={`${BAR_BUTTON} disabled:opacity-60`}>
                  {upload.isUploading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Upload className="h-3.5 w-3.5" />}
                  {upload.isUploading ? 'Uploading...' : 'Upload'}
                </button>
              </>
            )}
            <button onClick={() => setCreating(true)} className={BAR_BUTTON}>
              <Plus className="h-3.5 w-3.5" />
              New artifact
            </button>
          </>
        }
      >
        {all.length > 0 && (
          <FilterPills
            label="Type"
            value={category}
            onChange={setCategory}
            options={CATEGORY_FILTERS.map((value) => {
              const count = value === 'all' ? matching.length : countOf(value);
              // A type with nothing in it is not a choice: it would only show an empty list.
              return { value, label: value === 'all' ? 'All' : CATEGORY_META[value].label, count, disabled: value !== 'all' && count === 0 };
            })}
          />
        )}
      </FilterBar>

      {all.length === 0 ? emptyState : (
        <>
          <List
            header={
              <ListHeader>
                <span className={COL.name}><SortHeader label="Name" sortKey="name" sort={sort} onToggle={toggle} /></span>
                <span className={COL.category}><SortHeader label="Type" sortKey="category" sort={sort} onToggle={toggle} /></span>
                <span className={COL.version}><SortHeader label="Version" sortKey="version" natural="desc" align="right" sort={sort} onToggle={toggle} /></span>
                <span className={`${COL.editor} pl-4`}><SortHeader label="Edited by" sortKey="editor" sort={sort} onToggle={toggle} /></span>
                <span className={COL.updated}><SortHeader label="Updated" sortKey="updated" natural="desc" align="right" sort={sort} onToggle={toggle} /></span>
                <span className={COL.end} />
              </ListHeader>
            }
          >
            {rows.map((r) => (
              <button
                key={r.id}
                type="button"
                onClick={() => setSelectedId(r.id)}
                className={`${LIST_ROW} ${LIST_ROW_HOVER} w-full text-left`}
              >
                <RowText className={COL.name} title={r.title} snippet={r.description || undefined} />
                <span className={COL.category}>
                  {r.category && <Tag tone={CATEGORY_TONES[r.category]}>{CATEGORY_META[r.category].label}</Tag>}
                </span>
                <span className={`${COL.version} text-xs tabular-nums text-zinc-500`}>{r.version === null ? '' : `v${r.version}`}</span>
                <span className={`${COL.editor} truncate pl-4 text-xs text-zinc-500`}>{r.editor}</span>
                <span className={`${COL.updated} text-xs tabular-nums text-zinc-500`}>{r.updatedAt ? formatTimeAgo(r.updatedAt) : '—'}</span>
                <span className={COL.end}><ChevronRight className="h-4 w-4 text-zinc-600" /></span>
              </button>
            ))}
          </List>
          {rows.length === 0 && (
            <div className="py-12 text-center">
              <p className="text-sm text-zinc-400">Nothing matches these filters</p>
              <button type="button" onClick={clearFilters} className="mt-3 rounded-md border border-zinc-700/50 px-3 py-1.5 text-xs text-zinc-300 transition-colors hover:bg-zinc-800">
                Clear filters
              </button>
            </div>
          )}
        </>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Create view
// ---------------------------------------------------------------------------

function ArtifactCreate({ existingTitles, onBack, onCreated }: Readonly<{
  existingTitles: string[];
  onBack: () => void;
  onCreated: (id: string) => void;
}>) {
  const [title, setTitle] = useState('');
  const [content, setContent] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSave = async () => {
    if (!title.trim() || !content.trim()) return;
    // POST is an upsert-by-title server-side; guard here so a human creating a
    // new doc can't silently overwrite an existing one (incl. agent-maintained).
    const collision = existingTitles.some((t) => t.toLowerCase() === title.trim().toLowerCase());
    if (collision) {
      setError('An artifact with this title already exists — open it to edit instead.');
      return;
    }
    setSaving(true);
    setError(null);
    const result = await artifactsService.createArtifact(title.trim(), content);
    setSaving(false);
    if (result.success && result.id) {
      onCreated(result.id);
    } else {
      setError(result.error || 'Failed to create artifact');
    }
  };

  return (
    <ChartPanel title="New artifact" subtitle="Create a living document">
      <div className="flex items-center justify-between mb-4">
        <button
          onClick={onBack}
          className="inline-flex items-center gap-1 text-xs text-zinc-400 hover:text-zinc-200 transition-colors"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Back
        </button>
        <button
          onClick={handleSave}
          disabled={saving || !title.trim() || !content.trim()}
          className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs text-green-400 hover:text-green-300 bg-green-500/10 hover:bg-green-500/20 border border-green-500/20 transition-colors disabled:opacity-50"
        >
          <Save className="h-3 w-3" />
          {saving ? 'Saving...' : 'Save'}
        </button>
      </div>

      <input
        type="text"
        value={title}
        onChange={(e) => setTitle(e.target.value)}
        placeholder="Artifact title"
        aria-label="Artifact title"
        className="w-full mb-3 px-3 py-2 rounded-lg bg-zinc-900 border border-zinc-700 text-sm text-zinc-200 placeholder-zinc-600 focus:outline-none focus:border-zinc-500"
      />
      <textarea
        value={content}
        onChange={(e) => setContent(e.target.value)}
        placeholder="Document content in markdown..."
        className="w-full h-96 px-4 py-3 rounded-lg bg-zinc-900 border border-zinc-700 text-sm text-zinc-300 font-mono focus:outline-none focus:border-zinc-500 resize-y"
      />
      {error && <p className="text-xs text-red-400 mt-2">{error}</p>}
    </ChartPanel>
  );
}

// ---------------------------------------------------------------------------
// Detail view
// ---------------------------------------------------------------------------

type DetailMode = 'view' | 'edit' | 'history';

function ArtifactDetail({ id, onBack, onDeleted }: Readonly<{
  id: string;
  onBack: () => void;
  onDeleted: () => void;
}>) {
  const [mode, setMode] = useState<DetailMode>('view');
  const [editContent, setEditContent] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [expandedVersionId, setExpandedVersionId] = useState<string | null>(null);

  const versionsKey = `artifact-versions:${id}`;
  const fetchVersions = () => artifactsService.getVersions(id);

  // Cached artifact body — re-opening the same artifact is served from cache.
  const { data: artifact = null, isLoading: loading, mutate: reloadArtifact, error: artifactError } = useQuery<ArtifactData | null>(
    `artifact:${id}`,
    () => artifactsService.getArtifact(id),
    { staleTime: 30_000, revalidateOnFocus: false },
  );

  // Version list — only fetched on the History tab, then cached across visits.
  const { data: versionsData, isLoading: loadingVersions, error: versionsError } = useQuery<{
    versions: ArtifactVersion[];
    currentVersionId: string | null;
  }>(
    mode === 'history' ? versionsKey : null,
    fetchVersions,
    { staleTime: 30_000, revalidateOnFocus: false },
  );
  const versions = versionsData?.versions ?? [];
  const currentVersionId = versionsData?.currentVersionId ?? null;

  // Expanded version body — fetched on expand, then cached per version so
  // re-expanding is instant.
  const { data: expandedVersion, isLoading: loadingVersionContent } = useQuery<ArtifactVersionDetail | null>(
    expandedVersionId ? `artifact-version:${id}:${expandedVersionId}` : null,
    () => artifactsService.getVersion(id, expandedVersionId!),
    { staleTime: 60_000, revalidateOnFocus: false },
  );

  // Seed the edit buffer from the loaded content. The functional update also
  // seeds when the artifact resolves *after* the user already switched to Edit
  // (otherwise the editor stays blank), while never clobbering an in-progress edit.
  useEffect(() => {
    if (!artifact) return;
    setEditContent((prev) => (mode === 'edit' && prev !== '' ? prev : artifact.content));
  }, [artifact, mode]);

  const handleSave = async () => {
    if (!editContent.trim()) return;
    setSaving(true);
    setError(null);
    const result = await artifactsService.updateArtifact(id, editContent);
    setSaving(false);
    if (result.success) {
      await reloadArtifact();
      // A save creates a new version — drop the stale version-list cache.
      queryClient.invalidate(versionsKey, fetchVersions, { staleTime: 30_000 }).catch(() => {});
      setMode('view');
    } else {
      setError(result.error || 'Failed to save');
    }
  };

  const handleDelete = async () => {
    setDeleting(true);
    setError(null);
    const result = await artifactsService.deleteArtifact(id);
    setDeleting(false);
    if (!result.success) {
      setConfirmingDelete(false);
      setError(result.error || 'Failed to delete artifact');
      return;
    }
    onDeleted();
  };

  const handleRestore = async (versionId: string) => {
    const result = await artifactsService.restoreVersion(id, versionId);
    if (result.success) {
      await reloadArtifact();
      await queryClient.invalidate(versionsKey, fetchVersions, { staleTime: 30_000 });
    } else {
      setError(result.error || 'Failed to restore version');
    }
  };

  const toggleVersion = (versionId: string) => {
    setExpandedVersionId((prev) => (prev === versionId ? null : versionId));
  };

  const segBtn = (m: DetailMode, label: string, Icon: typeof Eye) => (
    <button
      onClick={() => setMode(m)}
      className={`inline-flex items-center gap-1 px-2.5 py-1 text-xs font-medium rounded-md transition-colors ${
        mode === m ? 'bg-zinc-700 text-zinc-100' : 'text-zinc-400 hover:text-zinc-200'
      }`}
    >
      <Icon className="h-3 w-3" />
      {label}
    </button>
  );

  return (
    <ChartPanel title={artifact?.title ?? 'Artifact'} subtitle={artifact ? `Version ${artifact.version}` : undefined} loading={loading}>
      <div className="flex items-center mb-4 gap-3">
        <button
          onClick={onBack}
          className="inline-flex items-center gap-1 text-xs text-zinc-400 hover:text-zinc-200 transition-colors shrink-0"
        >
          <ArrowLeft className="h-3.5 w-3.5" />
          Back
        </button>

        <div className="flex items-center gap-1 bg-zinc-800/40 rounded-lg p-0.5 ml-auto">
          {segBtn('view', 'View', Eye)}
          {segBtn('edit', 'Edit', Edit2)}
          {segBtn('history', 'History', History)}
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {confirmingDelete ? (
            <>
              <button
                onClick={handleDelete}
                disabled={deleting}
                className="inline-flex items-center gap-1 px-2 py-1 rounded text-[11px] text-red-400 hover:text-red-300 bg-red-500/10 hover:bg-red-500/20 border border-red-500/20 transition-colors disabled:opacity-50"
              >
                {deleting ? <Loader2 className="h-3 w-3 animate-spin" /> : <Trash2 className="h-3 w-3" />}
                Confirm
              </button>
              <button
                onClick={() => setConfirmingDelete(false)}
                className="inline-flex items-center px-2 py-1 rounded text-[11px] text-zinc-400 hover:text-zinc-200 hover:bg-zinc-800 transition-colors"
              >
                Cancel
              </button>
            </>
          ) : (
            <button
              onClick={() => setConfirmingDelete(true)}
              aria-label="Delete artifact"
              className="p-1.5 rounded text-zinc-500 hover:text-red-400 hover:bg-red-500/10 transition-colors"
            >
              <Trash2 className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>

      {error && <p className="text-xs text-red-400 mb-3">{error}</p>}

      {!loading && !artifact && (
        <EmptyState icon={BookOpen} message={artifactError ? "Couldn't load artifact" : 'Artifact not found'} />
      )}

      {artifact && mode === 'view' && (
        <ArtifactMarkdown content={artifact.content} />
      )}

      {artifact && mode === 'edit' && (
        <div>
          <textarea
            value={editContent}
            onChange={(e) => setEditContent(e.target.value)}
            className="w-full h-96 px-4 py-3 rounded-lg bg-zinc-900 border border-zinc-700 text-sm text-zinc-300 font-mono focus:outline-none focus:border-zinc-500 resize-y"
            placeholder="Document content in markdown..."
          />
          <div className="flex items-center gap-2 mt-3">
            <button
              onClick={handleSave}
              disabled={saving || !editContent.trim()}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs text-green-400 hover:text-green-300 bg-green-500/10 hover:bg-green-500/20 border border-green-500/20 transition-colors disabled:opacity-50"
            >
              <Save className="h-3 w-3" />
              {saving ? 'Saving...' : 'Save'}
            </button>
            <button
              onClick={() => { setEditContent(artifact.content); setMode('view'); }}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs text-zinc-400 hover:text-zinc-200 hover:bg-zinc-800 transition-colors"
            >
              <X className="h-3 w-3" />
              Cancel
            </button>
          </div>
        </div>
      )}

      {artifact && mode === 'history' && (
        <div>
          {loadingVersions ? (
            <div className="flex items-center justify-center py-8 text-zinc-500">
              <Loader2 className="h-4 w-4 animate-spin" />
            </div>
          ) : versions.length === 0 ? (
            <p className="text-xs text-zinc-500 py-4">
              {versionsError ? "Couldn't load version history." : 'No version history available.'}
            </p>
          ) : (
            <div className="space-y-1 max-h-[28rem] overflow-y-auto">
              {versions.map((v) => {
                const isExpanded = expandedVersionId === v.id;
                return (
                  <div
                    key={v.id}
                    className="rounded-md bg-zinc-800/40 border border-zinc-800 hover:border-zinc-700 transition-colors overflow-hidden"
                  >
                    <div className="flex items-center justify-between py-2 px-3 gap-2">
                      <button
                        onClick={() => toggleVersion(v.id)}
                        aria-expanded={isExpanded}
                        className="flex items-center gap-2.5 min-w-0 flex-1 text-left"
                      >
                        <ChevronRight
                          className={`h-3.5 w-3.5 text-zinc-500 shrink-0 transition-transform ${isExpanded ? 'rotate-90' : ''}`}
                        />
                        <span className="inline-flex items-center px-1.5 py-0.5 rounded bg-zinc-700/60 text-[10px] font-mono text-zinc-300">
                          v{v.versionNumber}
                        </span>
                        <span className="inline-flex items-center px-1.5 py-0.5 rounded bg-zinc-700/40 text-[10px] text-zinc-400 capitalize">
                          {v.source}
                        </span>
                        <span className="text-[10px] text-zinc-500">
                          {v.createdAt
                            ? new Date(v.createdAt).toLocaleString(undefined, {
                                month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
                              })
                            : '—'}
                        </span>
                      </button>
                      {v.id === currentVersionId ? (
                        <span className="inline-flex items-center px-2 py-1 rounded-md text-[11px] text-green-400 bg-green-500/10 border border-green-500/20 shrink-0">
                          Current
                        </span>
                      ) : (
                        <button
                          onClick={() => handleRestore(v.id)}
                          className="inline-flex items-center gap-1 px-2 py-1 rounded-md text-[11px] text-blue-400 hover:text-blue-300 bg-blue-500/10 hover:bg-blue-500/20 border border-blue-500/20 transition-colors shrink-0"
                        >
                          <RotateCcw className="h-3 w-3" />
                          Restore
                        </button>
                      )}
                    </div>
                    {isExpanded && (
                      <div className="border-t border-zinc-800 px-4 py-3">
                        <VersionContent loading={loadingVersionContent} version={expandedVersion} />
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}
    </ChartPanel>
  );
}
