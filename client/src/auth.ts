import { loginForwardingHeaders } from "@/lib/login-address.mjs"
import { fetchFromBackend } from "@/lib/backend-url"
import NextAuth, { CredentialsSignin } from "next-auth"
import Credentials from "next-auth/providers/credentials"

// Surfaces as `result.code` from signIn(), so the form can point to SSO.
class SsoRequiredError extends CredentialsSignin {
  code = "sso_required"
}

const ROLE_REVALIDATE_SECONDS = 60 // re-check role/org every 60 seconds

type RefreshResult = {
  role: string
  orgId: string | null
  orgName: string | null
  mustChangePassword: boolean
  emailVerified: boolean
  isGithubProvisioned: boolean
} | null | "not_found"

// Parallel middleware requests for one user share one in-flight fetch.
// Keyed by user: the response carries that user's role and org, so joining
// another user's fetch would write their fields into this session.
const inflightByUser = new Map<string, Promise<RefreshResult>>()

// A failed refresh never advances lastRefreshedAt, so without a cooldown every
// request re-hits /api/auth/me while the backend is struggling. Tracked per
// user so one user's failure can't defer another user's revalidation.
// An explicit session update bypasses it: org switch retries that path on
// purpose after the first call loses the 3s timeout.
const refreshBackoff = new Map<string, { failures: number; until: number }>()
const BACKOFF_BASE_MS = 2000
const BACKOFF_MAX_MS = 60_000

async function refreshUserFromBackend(
  userId: string,
  options?: { force?: boolean },
): Promise<RefreshResult> {
  const existing = inflightByUser.get(userId)
  if (existing) return existing

  // Org-switch retries must reach the backend; cooldown is only for periodic checks
  const cooldown = refreshBackoff.get(userId)
  if (!options?.force && cooldown && Date.now() < cooldown.until) return null

  const pending = doRefreshUserFromBackend(userId)
    .then(result => {
      if (result === null) {
        // Exponential backoff with jitter, capped
        const failures = (refreshBackoff.get(userId)?.failures ?? 0) + 1
        const delay = Math.min(BACKOFF_MAX_MS, BACKOFF_BASE_MS * 2 ** (failures - 1))
        // Jitter only spreads retries across pods; it needs no secure randomness
        const jitter = crypto.getRandomValues(new Uint32Array(1))[0] / 2 ** 32
        refreshBackoff.set(userId, { failures, until: Date.now() + delay * (0.5 + jitter / 2) })
      } else {
        // Backend answered — resume normal refresh cadence
        refreshBackoff.delete(userId)
      }
      return result
    })
    .finally(() => {
      // A newer refresh for this user may already have replaced this promise
      if (inflightByUser.get(userId) === pending) inflightByUser.delete(userId)
    })

  inflightByUser.set(userId, pending)
  return pending
}

async function doRefreshUserFromBackend(userId: string): Promise<RefreshResult> {
  const backendUrl = process.env.BACKEND_URL
  if (!backendUrl) return null

  try {
    const controller = new AbortController()
    const abortTimeout = setTimeout(() => controller.abort(), 5000)

    // Promise.race guarantees we return within 3s at the JS level, even if
    // the runtime's native TCP layer is blocked retransmitting on a stale
    // socket (which ignores AbortController for up to ~20s).
    const result = await Promise.race<RefreshResult>([
      (async () => {
        const headers: Record<string, string> = { "X-User-ID": userId }
        const internalSecret = process.env.INTERNAL_API_SECRET
        if (internalSecret) headers["X-Internal-Secret"] = internalSecret
        const res = await fetchFromBackend(`${backendUrl}/api/auth/me`, {
          headers,
          cache: "no-store",
          signal: controller.signal,
        })
        clearTimeout(abortTimeout)
        if (res.status === 404) return "not_found" as const
        if (!res.ok) return null
        return await res.json()
      })(),
      new Promise<null>(resolve => setTimeout(() => resolve(null), 3000)),
    ])

    clearTimeout(abortTimeout)
    return result
  } catch (err) {
    // Intentionally return null on failure so the JWT keeps its current
    // values and the user isn't logged out by a transient backend error.
    console.error("Failed to refresh user from backend:", err)
    return null
  }
}

export const { handlers, signIn, signOut, auth } = NextAuth({
  // trustHost: true in development, false in production
  // In production, Auth.js will use FRONTEND_URL or infer from request headers
  trustHost: true,
  secret: process.env.AUTH_SECRET,
  providers: [
    Credentials({
      name: "credentials",
      credentials: {
        email: { label: "Email", type: "email" },
        password: { label: "Password", type: "password" }
      },
      authorize: async (credentials, request) => {
        if (!credentials?.email || !credentials?.password) {
          return null
        }

        const backendUrl = process.env.BACKEND_URL
        if (!backendUrl) {
          console.error("BACKEND_URL environment variable is not set")
          return null
        }

        const loginController = new AbortController()
        const loginTimeout = setTimeout(() => loginController.abort(), 10000)
        const response = await fetchFromBackend(`${backendUrl}/api/auth/login`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            ...loginForwardingHeaders(request.headers, process.env.AUTH_TRUST_INGRESS_CLIENT_IP === "true"),
            ...(process.env.INTERNAL_API_SECRET ? { "X-Internal-Secret": process.env.INTERNAL_API_SECRET } : {}),
          },
          body: JSON.stringify({
            email: credentials.email,
            password: credentials.password
          }),
          signal: loginController.signal,
        })
        clearTimeout(loginTimeout)

        // Org requires SSO for this account; password was right but isn't enough
        if (response.status === 403) {
          const body = await response.json().catch(() => ({}))
          if (body?.error === "sso_required") throw new SsoRequiredError()
        }

        if (!response.ok) {
          console.error("Login failed:", response.status)
          return null
        }
        
        const user = await response.json()
        return user // { id, email, name, role, orgId, orgName }
      }
    }),
    Credentials({
      // One-time handoff token from the GitHub one-click signup flow. The
      // backend burns the token on first redemption, so this can only ever
      // establish a session once per signup.
      id: "handoff",
      name: "handoff",
      credentials: {
        token: { label: "Token", type: "text" }
      },
      authorize: async (credentials) => {
        if (!credentials?.token) return null

        const backendUrl = process.env.BACKEND_URL
        if (!backendUrl) {
          console.error("BACKEND_URL environment variable is not set")
          return null
        }

        const controller = new AbortController()
        const timeout = setTimeout(() => controller.abort(), 10000)
        try {
          const response = await fetchFromBackend(`${backendUrl}/api/auth/handoff`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token: credentials.token }),
            signal: controller.signal,
          })
          if (!response.ok) {
            console.error("Handoff exchange failed:", response.status)
            return null
          }
          return await response.json()
        } catch (err) {
          console.error("Handoff exchange error:", err)
          return null
        } finally {
          clearTimeout(timeout)
        }
      }
    })
  ],
  session: {
    strategy: "jwt",
    maxAge: 7 * 24 * 60 * 60 // 7 days
  },
  pages: {
    signIn: "/sign-in",
    error: "/sign-in"
  },
  callbacks: {
    async jwt({ token, user, trigger }) {
      if (user) {
        token.id = user.id
        token.email = user.email
        token.name = user.name
        token.role = user.role
        token.orgId = user.orgId
        token.orgName = user.orgName
        token.mustChangePassword = user.mustChangePassword
        token.emailVerified = user.emailVerified
        token.isGithubProvisioned = user.isGithubProvisioned
        token.lastRefreshedAt = Math.floor(Date.now() / 1000)
        return token
      }

      const lastRefreshed = (token.lastRefreshedAt as number) || 0
      const now = Math.floor(Date.now() / 1000)

      if (trigger === "update" || now - lastRefreshed > ROLE_REVALIDATE_SECONDS) {
        // "update" is the org-switch retry loop — it can't sit out the cooldown
        const fresh = await refreshUserFromBackend(token.id as string, {
          force: trigger === "update",
        })
        if (fresh === "not_found") {
          // User no longer exists in DB (stale session after DB reset).
          // Wipe the token so the session callback produces an empty
          // session, which middleware treats as logged-out.
          token.id = undefined
          token.email = undefined
          token.name = undefined
          token.lastRefreshedAt = now
          return token
        }
        if (fresh) {
          token.role = fresh.role
          token.orgId = fresh.orgId
          token.orgName = fresh.orgName
          token.mustChangePassword = fresh.mustChangePassword
          token.emailVerified = fresh.emailVerified
          token.isGithubProvisioned = fresh.isGithubProvisioned
          token.lastRefreshedAt = now
        }
      }

      return token
    },
    session({ session, token }) {
      if (token) {
        session.userId = token.id as string
        session.orgId = (token.orgId as string) ?? undefined
        if (session.user) {
          session.user.id = token.id as string
          session.user.email = token.email as string
          session.user.name = token.name as string
          session.user.role = token.role as string
          session.user.orgId = (token.orgId as string) ?? undefined
          session.user.orgName = (token.orgName as string) ?? undefined
          session.user.mustChangePassword = token.mustChangePassword as boolean
          session.user.emailVerified = token.emailVerified as boolean
          session.user.isGithubProvisioned = token.isGithubProvisioned as boolean
        }
      }
      return session
    }
  }
})
