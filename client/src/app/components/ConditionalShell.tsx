"use client"

import { usePathname } from "next/navigation"
import ClientShell from "./ClientShell"

export default function ConditionalShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname()

  const isAuthPage = pathname?.startsWith("/sign-in") || pathname?.startsWith("/setup-org") || pathname?.startsWith("/onboarding")
  const isLegalPage = pathname?.startsWith("/terms")
  const isTransitionPage = pathname?.startsWith("/org/switching")
  // Full-screen cards, and the claim link is opened by people who are signed out.
  const isLaptopCard = pathname?.startsWith("/laptop/claim") || pathname?.startsWith("/laptop/keep")

  if (isAuthPage || isLegalPage || isTransitionPage || isLaptopCard) {
    return <>{children}</>
  }

  return <ClientShell>{children}</ClientShell>
}
