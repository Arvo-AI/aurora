"use client"

import { useState } from "react"
import { signIn, useSession } from "next-auth/react"

// A claim link signed this person in with no email. This is where they add
// one, which is what makes the workspace theirs past its first days.
export default function KeepWorkspacePage() {
  const { update } = useSession()
  const [email, setEmail] = useState("")
  const [password, setPassword] = useState("")
  const [error, setError] = useState("")
  const [working, setWorking] = useState(false)

  const keep = async (event: React.FormEvent) => {
    event.preventDefault()
    setWorking(true)
    setError("")
    try {
      const response = await fetch("/api/laptops/keep", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password }),
      })
      const data = await response.json().catch(() => ({}))
      if (!response.ok) {
        setError(data.error || "Your email could not be saved.")
        setWorking(false)
        return
      }
      // A fresh session, so it carries the new email. If that fails the old
      // session still works: refresh it instead.
      const result = await signIn("credentials", { email, password, redirect: false })
      if (!result?.ok) await update()
      window.location.replace("/")
    } catch {
      setError("Your email could not be saved. Check your connection and try again.")
      setWorking(false)
    }
  }

  const field = "w-full rounded-md border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-900 px-3 py-2 text-sm text-gray-900 dark:text-white"

  return (
    <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-gray-50 to-gray-100 dark:from-gray-900 dark:to-black py-12 px-4 sm:px-6 lg:px-8">
      <div className="max-w-lg w-full space-y-8">
        <div className="text-center">
          <h2 className="text-3xl font-extrabold text-gray-900 dark:text-white">Keep this workspace</h2>
          <p className="mt-2 text-sm text-gray-600 dark:text-gray-300">
            Add an email and a password. The workspace stays, and you can sign in again without your laptop.
          </p>
        </div>
        <form onSubmit={keep} className="bg-white dark:bg-gray-800 p-8 rounded-lg shadow-xl space-y-4">
          <label className="block space-y-1">
            <span className="text-sm text-gray-700 dark:text-gray-200">Email</span>
            <input type="email" required autoComplete="email" value={email}
              onChange={(e) => setEmail(e.target.value)} className={field} />
          </label>
          <label className="block space-y-1">
            <span className="text-sm text-gray-700 dark:text-gray-200">Password (8 characters or more)</span>
            <input type="password" required minLength={8} autoComplete="new-password" value={password}
              onChange={(e) => setPassword(e.target.value)} className={field} />
          </label>
          {error && <p className="text-sm text-red-600 dark:text-red-400">{error}</p>}
          <button type="submit" disabled={working}
            className="w-full rounded-md bg-gray-900 dark:bg-white px-4 py-2.5 text-sm font-medium text-white dark:text-gray-900 disabled:opacity-50">
            {working ? "Saving..." : "Keep this workspace"}
          </button>
          <p className="text-xs text-gray-500 dark:text-gray-400">
            Already have an Aurora account? Sign in to it, run <code>aurora claim</code> on your laptop, and open the link it prints.
          </p>
        </form>
      </div>
    </div>
  )
}
