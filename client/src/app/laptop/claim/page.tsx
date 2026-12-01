"use client"

import { Suspense, useState } from "react"
import { useSearchParams } from "next/navigation"
import { useSession } from "next-auth/react"

type Outcome = "joined" | "moved" | "already"

const DONE: Record<Outcome, string> = {
  joined: "This workspace is yours now. Everything Aurora has learned so far came with it.",
  moved: "The laptop is connected to your organization. Aurora will map what it can reach from there.",
  already: "This workspace is already yours.",
}

function ClaimCard() {
  const code = useSearchParams().get("code") || ""
  const { data: session } = useSession()
  const [error, setError] = useState("")
  const [done, setDone] = useState<Outcome | null>(null)
  const [working, setWorking] = useState(false)

  const claim = async () => {
    setWorking(true)
    setError("")
    try {
      const response = await fetch("/api/laptops/claim", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code }),
      })
      const data = await response.json().catch(() => ({}))
      if (!response.ok) {
        setError(data.error || "The claim could not be completed.")
        setWorking(false)
        return
      }
      setDone((data.outcome as Outcome) || "already")
      // Joining changes the organization this session belongs to.
      if (data.outcome === "joined") {
        window.setTimeout(() => window.location.replace("/org/switching"), 1500)
      }
    } catch {
      setError("The claim could not be completed. Check your connection and try again.")
      setWorking(false)
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-gray-50 to-gray-100 dark:from-gray-900 dark:to-black py-12 px-4 sm:px-6 lg:px-8">
      <div className="max-w-lg w-full space-y-8">
        <div className="text-center">
          <h2 className="text-3xl font-extrabold text-gray-900 dark:text-white">
            Keep your Aurora workspace
          </h2>
          <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
            The Aurora CLI on your laptop started a workspace with no account. Claim it to keep it.
          </p>
        </div>

        <div className="bg-white dark:bg-gray-800 p-8 rounded-lg shadow-xl space-y-4">
          {!code ? (
            <p className="text-sm text-red-600 dark:text-red-400">
              This link has no claim code. Run <code>aurora claim</code> on your laptop to get the full link.
            </p>
          ) : done ? (
            <>
              <p className="text-sm text-gray-700 dark:text-gray-200">{DONE[done]}</p>
              <a
                href="/incidents"
                className="inline-block rounded-md bg-gray-900 dark:bg-white px-4 py-2 text-sm font-medium text-white dark:text-gray-900"
              >
                Open Aurora
              </a>
            </>
          ) : (
            <>
              <p className="text-sm text-gray-700 dark:text-gray-200">
                Signed in as {session?.user?.email || "your account"}.
              </p>
              <ul className="list-disc pl-5 text-sm text-gray-600 dark:text-gray-300 space-y-1">
                <li>If your organization is new and empty, you join the laptop&apos;s workspace and keep what Aurora has already found.</li>
                <li>If your organization is already in use, the laptop joins it and Aurora maps it again from there.</li>
              </ul>
              {error && <p className="text-sm text-red-600 dark:text-red-400">{error}</p>}
              <button
                type="button"
                onClick={claim}
                disabled={working}
                className="w-full rounded-md bg-gray-900 dark:bg-white px-4 py-2.5 text-sm font-medium text-white dark:text-gray-900 disabled:opacity-50"
              >
                {working ? "Claiming..." : "Claim this workspace"}
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  )
}

export default function LaptopClaimPage() {
  return (
    <Suspense fallback={null}>
      <ClaimCard />
    </Suspense>
  )
}
