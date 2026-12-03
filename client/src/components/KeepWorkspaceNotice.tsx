"use client"

import { useEffect, useState } from "react"
import { usePathname } from "next/navigation"
import { useSession } from "next-auth/react"

// The address a workspace's first user has until they add their own. Only a
// hint for when to ask: the server decides what the workspace's state is.
const NO_EMAIL_YET = "@unclaimed.aurora.invalid"

function day(iso: string | null): string {
  if (!iso) return ""
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleDateString(undefined, { month: "long", day: "numeric" })
}

// Shown to someone a laptop's claim link signed in: the workspace has no email
// on it, and it stops on a date unless they add one.
export default function KeepWorkspaceNotice() {
  const { data: session } = useSession()
  const pathname = usePathname()
  const [stopsAt, setStopsAt] = useState<string | null | undefined>(undefined)
  const waiting = session?.user?.email?.endsWith(NO_EMAIL_YET) ?? false

  useEffect(() => {
    if (!waiting) return
    let stale = false
    fetch("/api/laptops/workspace")
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (!stale && data?.unclaimed) setStopsAt(data.stopsAt ?? null)
      })
      .catch(() => {})
    return () => {
      stale = true
    }
  }, [waiting])

  if (!waiting || stopsAt === undefined || pathname?.startsWith("/laptop/keep")) return null
  const until = day(stopsAt)

  return (
    <div className="fixed top-3 left-1/2 -translate-x-1/2 z-50 flex items-center gap-3 rounded-full border border-amber-400/40 bg-gray-900/95 px-4 py-2 shadow-2xl">
      <span className="text-xs text-white/80">
        This workspace has no email on it yet{until ? `, and it stops on ${until}` : ""}.
      </span>
      <a href="/laptop/keep" className="rounded-full bg-amber-400 px-3 py-1 text-xs font-medium text-gray-900">
        Add your email to keep it
      </a>
    </div>
  )
}
