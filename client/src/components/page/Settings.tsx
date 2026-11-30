import type { ReactNode } from 'react';

// Settings are written the way the lists are: open rows separated by hairlines,
// under a small section label. The name and one line about it on the left, the
// control on the right.

export function SettingsSection({ title, children }: { readonly title: string; readonly children: ReactNode }) {
  return (
    <section>
      <h2 className="border-b border-zinc-800 pb-2 text-xs font-medium text-zinc-500">{title}</h2>
      <div className="divide-y divide-zinc-800/60 border-b border-zinc-800/60">{children}</div>
    </section>
  );
}

export function SettingRow({ label, description, children }: {
  readonly label: string;
  readonly description?: ReactNode;
  /** The control: a button, a switch, a choice. */
  readonly children?: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center gap-x-6 gap-y-2 py-3.5">
      <div className="min-w-[240px] flex-1">
        <p className="text-sm font-medium text-zinc-100">{label}</p>
        {description && <p className="mt-0.5 text-[13px] leading-5 text-zinc-500">{description}</p>}
      </div>
      {children && <div className="flex shrink-0 items-center gap-2">{children}</div>}
    </div>
  );
}

/** The plain button a setting row uses. */
export const SETTING_BUTTON = 'flex h-8 items-center gap-1.5 rounded-md border border-zinc-700/50 bg-zinc-800 px-3 text-xs font-medium text-zinc-300 transition-colors hover:bg-zinc-700/80 hover:text-zinc-100 disabled:opacity-60';
