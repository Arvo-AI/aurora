'use client';

import { useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams, useRouter } from 'next/navigation';
import { AlertTriangle, ArrowLeft } from 'lucide-react';
import { useQuery } from '@/lib/query';
import { Button } from '@/components/ui/button';
import { Skeleton } from '@/components/ui/skeleton';
import { CHECKS_KEY, checksFetcher, useCheckRuns } from '../data';
import type { ChecksResponse } from '../types';
import { CheckView, QuestionView } from './view';

// One monitor, or one question, on a page of its own, framed like an incident's
// page: a bar with the way back, then the page in one column. The monitor itself
// comes from the list the Monitoring page reads, so opening it from there shows
// it at once; its runs are read by the view.

export default function MonitorPage() {
  const raw = useParams().id;
  const id = (Array.isArray(raw) ? raw[0] : raw) ?? '';
  const router = useRouter();

  // While a run someone asked for here is out, the list is asked again every few seconds.
  const [busy, setBusy] = useState(false);
  const { data, isLoading, error, mutate } = useQuery<ChecksResponse>(
    CHECKS_KEY,
    checksFetcher,
    // No retries: the next poll is the retry, as on the Monitoring page.
    { staleTime: busy ? 1_000 : 10_000, refreshInterval: busy ? 3_000 : 30_000, retryCount: 0 },
  );
  const reload = () => { void mutate(); };
  const { runStateOf, runThese, runErrors } = useCheckRuns(data?.checks, reload);

  const check = data?.checks.find((c) => c.id === id);
  const question = check ? undefined : data?.questions.find((q) => q.id === id);
  const canEdit = data?.can_edit ?? false;

  const inFlight = Boolean((check && runStateOf(check) === 'running') || question?.running);
  useEffect(() => { setBusy(inFlight); }, [inFlight]);

  // A deleted monitor leaves the list, so its page has nothing left to show.
  const leave = () => {
    reload();
    router.push('/monitor');
  };

  if (isLoading) {
    return (
      <div className="min-h-screen bg-background p-6">
        <div className="max-w-4xl mx-auto space-y-6">
          <Skeleton className="h-8 w-48 bg-zinc-800" />
          <Skeleton className="h-32 w-full bg-zinc-800 rounded-xl" />
          <Skeleton className="h-64 w-full bg-zinc-800 rounded-xl" />
        </div>
      </div>
    );
  }

  if (!check && !question) {
    // One failed poll does not take the page away: this is only reached with nothing loaded, or nothing found.
    let message = 'Monitor not found. It may have been deleted.';
    if (error && !data) message = 'Failed to load this monitor';
    else if (data && !data.enabled) message = 'Monitoring is turned off on this install (DETECTION_CHECKS_ENABLED).';
    return (
      <div className="min-h-screen bg-background flex items-center justify-center">
        <div className="text-center">
          <AlertTriangle className="w-12 h-12 text-red-500 mx-auto mb-4" />
          <p className="text-red-400 mb-4">{message}</p>
          <Button variant="outline" onClick={() => router.push('/monitor')}>
            <ArrowLeft className="w-4 h-4 mr-2" />
            Back to monitoring
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-background">
      {/* Sticky bar with the way back: full width, always on top. */}
      <div className="border-b border-zinc-800/50 bg-background/95 backdrop-blur-sm sticky top-0 z-30">
        <div className="px-6 py-3">
          <Link href="/monitor" className="inline-flex items-center gap-2 text-sm text-zinc-400 hover:text-zinc-50 transition-colors">
            <ArrowLeft className="w-4 h-4" />
            Back to monitoring
          </Link>
        </div>
      </div>

      <div className="max-w-5xl mx-auto px-8 py-8">
        {check ? (
          <CheckView
            check={check} canEdit={canEdit}
            runState={runStateOf(check)} runError={runErrors[check.id] ?? ''}
            onRun={() => { void runThese([check]); }} onChanged={reload} onDeleted={leave}
          />
        ) : question && (
          <QuestionView question={question} canEdit={canEdit} onChanged={reload} onDeleted={leave} />
        )}
      </div>
    </div>
  );
}
