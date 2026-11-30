'use client';

import { useEffect, useState, useRef, useCallback } from 'react';
import { useParams, useRouter } from 'next/navigation';
import Link from 'next/link';
import { incidentsService, Incident, StreamingThought } from '@/lib/services/incidents';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { ArrowLeft, AlertTriangle, GitMerge, Repeat } from 'lucide-react';
import IncidentCard from '../components/IncidentCard';
import ThoughtsPanel, { PANEL_WIDTH_DEFAULT } from '../components/ThoughtsPanel';

// After this long with no change the poll slows down. The page never declares
// a failure on its own: a model can think for many minutes without changing
// the incident row, and the server is what ends a run that is really stuck.
const STALE_POLL_MS = 5 * 60 * 1000;
const SLOW_POLL_INTERVAL_MS = 10_000;

export default function IncidentDetailPage() {
  const params = useParams();
  const router = useRouter();
  const [incident, setIncident] = useState<Incident | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showThoughts, setShowThoughts] = useState(false);
  const [thoughts, setThoughts] = useState<StreamingThought[]>([]);
  const [thoughtsPanelWidth, setThoughtsPanelWidth] = useState(PANEL_WIDTH_DEFAULT);
  const seenThoughtIdsRef = useRef<Set<string>>(new Set());
  const userClosedThoughtsRef = useRef<boolean>(false);
  const pollStartRef = useRef<number>(0);
  const lastUpdatedAtRef = useRef<string>('');
  // Poll, SSE and manual refresh all call getIncident; only the newest request may apply.
  const fetchSeqRef = useRef(0);
  // Bumped to restart the poll loop, e.g. after a continuation is started.
  const [pollKey, setPollKey] = useState(0);

  const applyIncidentData = useCallback((data: Incident) => {
    const newThoughts = data.streamingThoughts || [];
    const unseenThoughts = newThoughts.filter(t => {
      if (seenThoughtIdsRef.current.has(t.id)) return false;
      seenThoughtIdsRef.current.add(t.id);
      return true;
    });
    if (unseenThoughts.length > 0) {
      setThoughts(prev => [...prev, ...unseenThoughts]);
    }
    setError(null);
    setIncident(data);
    if (data.status === 'investigating' && !userClosedThoughtsRef.current) {
      setShowThoughts(true);
    }
  }, []);

  // Single fetch + poll loop — one effect, no duplicates
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout>;
    pollStartRef.current = 0;
    lastUpdatedAtRef.current = '';

    const fetchAndSchedule = async (isInitial: boolean) => {
      if (!active || !params.id) return;
      const seq = ++fetchSeqRef.current;
      try {
        const data = await incidentsService.getIncident(params.id as string);
        if (!active) return;
        if (!data) {
          if (isInitial && seq === fetchSeqRef.current) setError('Incident not found');
          return;
        }
        if (seq === fetchSeqRef.current) applyIncidentData(data);

        const needsPoll = data.status === 'investigating'
          || data.auroraStatus === 'running' || data.auroraStatus === 'summarizing';
        if (!needsPoll || !active) { pollStartRef.current = 0; return; }

        if (data.updatedAt !== lastUpdatedAtRef.current) {
          lastUpdatedAtRef.current = data.updatedAt;
          pollStartRef.current = Date.now();
        }
        if (!pollStartRef.current) pollStartRef.current = Date.now();
        const quiet = Date.now() - pollStartRef.current > STALE_POLL_MS;
        timer = setTimeout(() => fetchAndSchedule(false), quiet ? SLOW_POLL_INTERVAL_MS : 1000);
      } catch (e) {
        if (!active) return;
        if (isInitial) {
          // A newer request may already have rendered the page; only the latest may show the error.
          if (seq === fetchSeqRef.current) {
            setError('Failed to load incident');
            console.error('Failed to load incident:', e instanceof Error ? e.message : 'Unknown error');
          }
        } else {
          if (!pollStartRef.current) pollStartRef.current = Date.now();
          const quiet = Date.now() - pollStartRef.current > STALE_POLL_MS;
          timer = setTimeout(() => fetchAndSchedule(false), quiet ? SLOW_POLL_INTERVAL_MS : 2000);
        }
      } finally {
        if (isInitial && active) setLoading(false);
      }
    };

    fetchAndSchedule(true);
    return () => { active = false; clearTimeout(timer); };
  }, [params.id, applyIncidentData, pollKey]);

  // A fold lands after the RCA completes, i.e. after the poll loop above has
  // stopped, so refetch on incident events naming this incident as member or
  // anchor; this keeps the recurrence banner and the occurrences list current.
  useEffect(() => {
    const id = params.id as string;
    if (!id) return;
    let active = true;
    const es = new EventSource('/api/incidents/stream');
    es.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data);
        if (data.incident_id !== id && data.recurrence_of_incident_id !== id) return;
        const seq = ++fetchSeqRef.current;
        incidentsService.getIncident(id)
          .then(fresh => { if (active && fresh && seq === fetchSeqRef.current) applyIncidentData(fresh); })
          .catch(() => { /* the next event or a manual refresh retries */ });
      } catch { /* ignore malformed messages */ }
    };
    return () => { active = false; es.close(); };
  }, [params.id, applyIncidentData]);

  if (loading) {
    return (
      <div className="min-h-screen bg-background p-6">
        <div className="max-w-4xl mx-auto space-y-6">
          <Skeleton className="h-8 w-48 bg-zinc-800" />
          <Skeleton className="h-32 w-full bg-zinc-800 rounded-xl" />
          <Skeleton className="h-64 w-full bg-zinc-800 rounded-xl" />
          <Skeleton className="h-48 w-full bg-zinc-800 rounded-xl" />
        </div>
      </div>
    );
  }

  if (error || !incident) {
    return (
      <div className="min-h-screen bg-background flex items-center justify-center">
        <div className="text-center">
          <AlertTriangle className="w-12 h-12 text-red-500 mx-auto mb-4" />
          <p className="text-red-400 mb-4">{error || 'Incident not found'}</p>
          <Button
            variant="outline"
            onClick={() => router.push('/incidents')}
          >
            <ArrowLeft className="w-4 h-4 mr-2" />
            Back to incidents
          </Button>
        </div>
      </div>
    );
  }

  const duration = incidentsService.formatDuration(
    incident.startedAt
  );

  const refreshIncident = async () => {
    try {
      const seq = ++fetchSeqRef.current;
      const data = await incidentsService.getIncident(params.id as string);
      if (data && seq === fetchSeqRef.current) {
        setIncident(data);
      }
    } catch (e) {
      console.error('Failed to refresh incident:', e);
    }
  };

  return (
    <div className="min-h-screen bg-background">
      {/* Merged incident banner */}
      {incident.status === 'merged' && incident.mergedIntoIncidentId && (
        <div className="bg-zinc-900/50 border-b border-zinc-800 px-6 py-4">
          <div className="max-w-5xl mx-auto flex items-center gap-3 text-zinc-400">
            <GitMerge className="w-5 h-5 text-zinc-500" />
            <div>
              <p className="text-sm">
                This incident was merged into{' '}
                <Link 
                  href={`/incidents/${incident.mergedIntoIncidentId}`}
                  className="text-blue-400 hover:text-blue-300 font-medium"
                >
                  "{incident.mergedIntoTitle || 'another incident'}"
                </Link>
              </p>
              <p className="text-xs text-zinc-600 mt-1">
                Its RCA investigation has been stopped. View the main incident to see the combined analysis.
              </p>
            </div>
          </div>
        </div>
      )}

      {/* Recurrence banner — this incident was folded into an earlier anchor (root-cause dedup) */}
      {incident.recurrenceOf && (
        <div className="bg-zinc-900/50 border-b border-zinc-800 px-6 py-4">
          <div className="max-w-5xl mx-auto flex items-center gap-3 text-zinc-400">
            <Repeat className="w-5 h-5 text-zinc-500" />
            <div>
              <p className="text-sm">
                Occurrence of{' '}
                <Link
                  href={`/incidents/${incident.recurrenceOf}`}
                  className="text-blue-400 hover:text-blue-300 font-medium"
                >
                  &quot;{incident.recurrenceOfTitle || 'an earlier incident'}&quot;
                </Link>
              </p>
              <p className="text-xs text-zinc-600 mt-1">
                Aurora matched this alert to an earlier root cause. This occurrence&apos;s own investigation is kept below.
              </p>
            </div>
          </div>
        </div>
      )}

      {/* Sticky header with back button - full width, always on top */}
      <div className="border-b border-zinc-800/50 bg-background/95 backdrop-blur-sm sticky top-0 z-30">
        <div className="px-6 py-3">
          <Link href="/incidents" className="inline-flex items-center gap-2 text-sm text-zinc-400 hover:text-zinc-50 transition-colors">
            <ArrowLeft className="w-4 h-4" />
            Back to incidents
          </Link>
        </div>
      </div>

      <div className="flex">
        {/* Main content area */}
        <div
          className="flex-1 min-w-0"
          style={{ marginRight: showThoughts ? thoughtsPanelWidth : 0 }}
          onClick={() => {
            if (showThoughts) {
              setShowThoughts(false);
              userClosedThoughtsRef.current = true;
            }
          }}
        >
          {/* Main content - wider, more breathing room */}
          <div className="max-w-5xl mx-auto px-8 py-8">
            <IncidentCard
              incident={incident}
              duration={duration}
              showThoughts={showThoughts}
              onToggleThoughts={() => {
                const newValue = !showThoughts;
                setShowThoughts(newValue);
                // Track if user manually closed the panel
                if (!newValue) {
                  userClosedThoughtsRef.current = true;
                } else {
                  // Reset when user opens it again
                  userClosedThoughtsRef.current = false;
                }
              }}
              citations={incident.citations}
              onRefresh={refreshIncident}
              onInvestigationRestarted={() => setPollKey(k => k + 1)}
            />
          </div>
        </div>

        {/* Thoughts Panel - Right sidebar */}
        <ThoughtsPanel
          thoughts={thoughts}
          incident={incident}
          isVisible={showThoughts}
          onWidthChange={setThoughtsPanelWidth}
        />
      </div>
    </div>
  );
}
