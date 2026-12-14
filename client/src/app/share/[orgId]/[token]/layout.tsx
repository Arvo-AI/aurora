import type { Metadata } from 'next';

// Shared chat links must never end up in search results.
export const metadata: Metadata = { title: 'Shared chat · Aurora', robots: { index: false, follow: false } };

export default function ShareLayout({ children }: { children: React.ReactNode }) {
  return children;
}
