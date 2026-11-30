import type { ComponentType } from 'react';

// The one stat tile: a small label, one big number, an optional line under it.

export function StatCard({
  label, value, sub, icon: Icon,
}: Readonly<{
  label: string;
  value: string;
  sub?: string;
  icon?: ComponentType<{ className?: string }>;
}>) {
  return (
    <div className="bg-zinc-900/60 border border-zinc-800/80 rounded-xl p-4 hover:ring-1 hover:ring-white/5 transition-all duration-200">
      <div className="flex items-center gap-2 mb-2">
        {Icon && <Icon className="h-3.5 w-3.5 text-zinc-500" />}
        <span className="text-xs text-zinc-500 font-medium uppercase tracking-wider">{label}</span>
      </div>
      <p className="text-3xl font-semibold tracking-tight text-zinc-100" style={{ fontVariantNumeric: 'tabular-nums' }}>
        {value}
      </p>
      {sub && <p className="text-xs text-zinc-500 mt-1">{sub}</p>}
    </div>
  );
}
