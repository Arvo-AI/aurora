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
  // A shared chat link is opened by people who may be signed out or in another org.
  const isSharedChat = pathname?.startsWith("/share/")

  if (isAuthPage || isLegalPage || isTransitionPage || isLaptopCard || isSharedChat) {
    return <>{children}</>
  }

  return <ClientShell>{children}</ClientShell>
}
