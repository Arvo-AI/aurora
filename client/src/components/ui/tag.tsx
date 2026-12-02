import type { ReactNode } from 'react';

// The one tag style for the app: a tinted background, a matching border and
// coloured text. Pages pick a tone; they do not write their own colours.

export type Tone = 'red' | 'orange' | 'amber' | 'yellow' | 'green' | 'blue' | 'sky' | 'indigo' | 'purple' | 'zinc';

const TONES: Record<Tone, string> = {
  red: 'bg-red-500/10 text-red-400 border-red-500/20',
  orange: 'bg-orange-500/10 text-orange-400 border-orange-500/20',
  amber: 'bg-amber-500/10 text-amber-400 border-amber-500/20',
  yellow: 'bg-yellow-500/10 text-yellow-400 border-yellow-500/20',
  green: 'bg-emerald-500/10 text-emerald-400 border-emerald-500/20',
  blue: 'bg-blue-500/10 text-blue-400 border-blue-500/20',
  sky: 'bg-sky-500/10 text-sky-400 border-sky-500/20',
  indigo: 'bg-indigo-500/10 text-indigo-400 border-indigo-500/20',
  purple: 'bg-purple-500/10 text-purple-400 border-purple-500/20',
  zinc: 'bg-zinc-500/10 text-zinc-400 border-zinc-500/20',
};

const DOTS: Record<Tone, string> = {
  red: 'bg-red-400',
  orange: 'bg-orange-400',
  amber: 'bg-amber-400',
  yellow: 'bg-yellow-400',
  green: 'bg-emerald-400',
  blue: 'bg-blue-400',
  sky: 'bg-sky-400',
  indigo: 'bg-indigo-400',
  purple: 'bg-purple-400',
  zinc: 'bg-zinc-400',
};

const SIZES = {
  sm: 'px-1.5 py-0.5 text-[11px] leading-4',
  md: 'px-2 py-0.5 text-xs leading-5',
};

export function Tag({ tone = 'zinc', size = 'sm', dot = false, pulse = false, title, className = '', children }: {
  readonly tone?: Tone;
  readonly size?: keyof typeof SIZES;
  /** A small status dot before the label. */
  readonly dot?: boolean;
  /** The dot pulses: something is in progress. */
  readonly pulse?: boolean;
  readonly title?: string;
  readonly className?: string;
  readonly children: ReactNode;
}) {
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1.5 whitespace-nowrap rounded border font-medium ${SIZES[size]} ${TONES[tone]} ${className}`}
    >
      {dot && <span className={`h-1.5 w-1.5 rounded-full ${DOTS[tone]} ${pulse ? 'animate-pulse' : ''}`} />}
      {children}
    </span>
  );
}

const SEVERITY_TONES: Record<string, Tone> = {
  critical: 'red',
  high: 'orange',
  medium: 'yellow',
  low: 'blue',
};

/** A monitor's priority: the same four words and colours as an incident's severity. */
export function PriorityTag({ priority, size, className }: {
  readonly priority: string;
  readonly size?: keyof typeof SIZES;
  readonly className?: string;
}) {
  const value = priority.toLowerCase();
  return (
    <Tag tone={SEVERITY_TONES[value] ?? 'zinc'} size={size} className={className} title={`${value} priority`}>
      {value.charAt(0).toUpperCase() + value.slice(1)}
    </Tag>
  );
}

/** Severity, said in one word: "Critical", not "critical severity". */
export function SeverityTag({ severity, size, className }: {
  readonly severity: string | null | undefined;
  readonly size?: keyof typeof SIZES;
  readonly className?: string;
}) {
  const value = (severity || 'unknown').toLowerCase();
  return (
    <Tag tone={SEVERITY_TONES[value] ?? 'zinc'} size={size} className={className} title={`${value} severity`}>
      {value.charAt(0).toUpperCase() + value.slice(1)}
    </Tag>
  );
}
