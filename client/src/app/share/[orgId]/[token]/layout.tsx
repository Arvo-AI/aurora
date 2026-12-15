import type { Metadata } from 'next';
import { ThemeProvider } from 'next-themes';

// Shared chat links must never end up in search results.
export const metadata: Metadata = { title: 'Shared chat · Aurora', robots: { index: false, follow: false } };

// Outside the app shell (readers may be signed out), so it brings the app's theme itself.
export default function ShareLayout({ children }: { children: React.ReactNode }) {
  return (
    <ThemeProvider attribute="class" defaultTheme="dark">
      <div className="min-h-screen bg-background text-foreground">{children}</div>
    </ThemeProvider>
  );
}
