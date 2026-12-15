import { auth } from "@/auth"
import { NextResponse } from "next/server"
import { ROLE_ADMIN } from "@/lib/roles"
import { hasUnsafePathname } from "@/lib/backend-path"

// Public routes that don't require authentication
const publicRoutes = [
  "/sign-in",
  "/terms",
  "/api/auth/callback",  // NextAuth callbacks
  "/api/auth/signin",     // NextAuth sign-in
  "/api/auth/signout",    // NextAuth sign-out
  "/api/auth/session",    // NextAuth session
  "/api/auth/providers",  // NextAuth providers
  "/api/auth/csrf",       // NextAuth CSRF
  "/api/auth/change-password", // Password change API
  "/api/auth/setup-org",  // Org setup for org-less users
  "/api/auth/register",   // Public registration endpoint
  "/api/auth/verify-email", // Email verification
  "/api/auth/resend-verification", // Resend verification code
  "/api/auth/forgot-password", // Reset-code request (caller is locked out)
  "/api/auth/reset-password", // Reset completion (emailed code is the proof)
  "/api/auth/password-reset-available", // Whether SMTP is configured (no account data)
  "/api/auth/sso-discover", // Email domain -> SSO login URL (caller isn't signed in yet)
  "/api/slack/signin-available", // Whether to show "Continue with Slack" (no account data)
  "/google-chat/events",  // Google Chat event POSTs (rewritten to backend)
  "/cli/v1",              // aurora CLI on a laptop (rewritten to backend, Bearer token)
  "/laptop/claim",        // A laptop's claim link: signs a signed-out visitor in to its workspace
  "/api/laptops/enter",   // The exchange behind that link (the link is the proof)
  "/api/ping",            // Connection health check
  "/share",               // A chat shared by link (the backend decides who may read it)
  "/api/shared-chats",    // The read behind that page
]

// Routes that should redirect authenticated users away
const authRoutes = ["/sign-in"]

// Strips framework/runtime fingerprint headers from every outgoing response.
// Note: x-nextjs-* headers on cached responses are injected by Next.js after
// middleware runs, so the authoritative strip belongs at the CDN/proxy layer
// (Cloudflare Transform Rules, Nginx, etc.). These deletes remain as defense
// in depth for dynamic responses where middleware headers propagate.
function sanitizeResponse(response: NextResponse): NextResponse {
  response.headers.delete('x-powered-by')
  response.headers.delete('x-nextjs-cache')
  response.headers.delete('x-nextjs-prerender')
  response.headers.delete('x-nextjs-stale-time')
  response.headers.delete('server-timing')
  return response
}

export default auth((req) => {
  const { nextUrl } = req

  // Route handlers put path parts into backend URLs, and a "." or ".." part
  // (however it is encoded) would make that URL resolve to another backend route.
  // No page or API path here legitimately contains one.
  if (hasUnsafePathname(nextUrl.pathname)) {
    return sanitizeResponse(NextResponse.json({ error: "Invalid path" }, { status: 400 }))
  }

  const isLoggedIn = !!req.auth?.user?.id
  
  const isPublicRoute = publicRoutes.some(route =>
    nextUrl.pathname === route || nextUrl.pathname.startsWith(`${route}/`)
  )
  const isAuthRoute = authRoutes.some(route =>
    nextUrl.pathname.startsWith(route)
  )
  const isApiRoute = nextUrl.pathname.startsWith('/api/')
  const isAdminRoute = nextUrl.pathname.startsWith('/admin') || nextUrl.pathname.startsWith('/api/admin')
  const isChangePasswordRoute = nextUrl.pathname.startsWith('/sign-in') && nextUrl.searchParams.get('mode') === 'change-password'
  const isSetupOrgRoute = nextUrl.pathname.startsWith('/setup-org')
  const isOrgSwitching = nextUrl.pathname.startsWith('/org/switching')

  // Redirect /sign-up to /sign-in?mode=signup (sign-up is now handled by the sign-in page)
  if (nextUrl.pathname.startsWith("/sign-up")) {
    const redirectUrl = new URL("/sign-in", nextUrl)
    nextUrl.searchParams.forEach((value, key) => redirectUrl.searchParams.set(key, value))
    redirectUrl.searchParams.set("mode", "signup")
    return sanitizeResponse(NextResponse.redirect(redirectUrl))
  }

  // If user is logged in and tries to access auth pages, redirect to home
  // (but not if they're on verify-email or change-password modes)
  const signInMode = nextUrl.searchParams.get('mode')
  // A pending GitHub install (gh_claim, gh_new) is finished on /sign-in, also
  // for someone already signed in, and the install-request notice shows there.
  const isGithubClaim = nextUrl.pathname.startsWith('/sign-in')
    && (nextUrl.searchParams.has('gh_claim') || nextUrl.searchParams.has('gh_new')
        || nextUrl.searchParams.get('notice') === 'github_install_requested')
  if (isAuthRoute && isLoggedIn && !isGithubClaim && signInMode !== 'verify-email' && signInMode !== 'change-password') {
    return sanitizeResponse(NextResponse.redirect(new URL("/", nextUrl)))
  }

  // Force password change: redirect to /sign-in?mode=change-password if flag is set.
  // GitHub-provisioned users also have mustChangePassword (unusable password) but
  // are NOT forced — they can set a password later from Profile Settings.
  if (isLoggedIn && req.auth?.user?.mustChangePassword && !req.auth?.user?.isGithubProvisioned && !isChangePasswordRoute && !isApiRoute) {
    return sanitizeResponse(NextResponse.redirect(new URL("/sign-in?mode=change-password", nextUrl)))
  }

  // Force email verification: redirect to /sign-in?mode=verify-email if not verified
  const isVerifyEmailRoute = nextUrl.pathname.startsWith('/sign-in') && nextUrl.searchParams.get('mode') === 'verify-email'
  if (isLoggedIn && req.auth?.user?.emailVerified === false
      && !isVerifyEmailRoute && !isChangePasswordRoute && !isApiRoute) {
    return sanitizeResponse(NextResponse.redirect(new URL("/sign-in?mode=verify-email", nextUrl)))
  }

  // Force org setup: redirect users without an org (or in Default Org) to create one
  const orgName = req.auth?.user?.orgName
  const needsOrg = !req.auth?.user?.orgId || (orgName && orgName.toLowerCase() === "default organization")
  if (isLoggedIn && needsOrg && !isSetupOrgRoute && !isOrgSwitching && !isChangePasswordRoute && !isApiRoute) {
    return sanitizeResponse(NextResponse.redirect(new URL("/setup-org", nextUrl)))
  }

  // If user is not logged in and tries to access protected route
  if (!isPublicRoute && !isLoggedIn) {
    // For API routes, return 401 JSON response instead of redirecting
    if (isApiRoute) {
      return sanitizeResponse(NextResponse.json(
        { error: "Unauthorized" },
        { status: 401 }
      ))
    }

    // For page routes, redirect to sign-in
    const callbackUrl = nextUrl.pathname + nextUrl.search
    const signInUrl = new URL("/sign-in", nextUrl)
    signInUrl.searchParams.set("callbackUrl", callbackUrl)
    return sanitizeResponse(NextResponse.redirect(signInUrl))
  }

  // Gate admin routes to admin role only
  if (isAdminRoute && isLoggedIn) {
    const role = req.auth?.user?.role
    if (role !== ROLE_ADMIN) {
      if (isApiRoute) {
        return sanitizeResponse(NextResponse.json({ error: "Forbidden" }, { status: 403 }))
      }
      return sanitizeResponse(NextResponse.redirect(new URL("/", nextUrl)))
    }
  }

  const response = NextResponse.next()

  const backendOrigin = process.env.PUBLIC_API_URL || process.env.NEXT_PUBLIC_BACKEND_URL || ''
  const wsOrigin = process.env.PUBLIC_WS_URL || process.env.NEXT_PUBLIC_WEBSOCKET_URL || ''
  const connectSrc = [
    "'self'",
    backendOrigin,
    wsOrigin,
    backendOrigin ? backendOrigin.replace(/^http/, 'ws') : '',
  ].filter(Boolean).join(' ')

  // Webpack dev HMR (FRONTEND_DEV_RUNTIME=node) needs unsafe-eval; Turbopack/bun does not.
  const scriptSrc =
    process.env.NODE_ENV === 'development' &&
    process.env.FRONTEND_DEV_RUNTIME === 'node'
      ? "script-src 'self' 'unsafe-inline' 'unsafe-eval'"
      : "script-src 'self' 'unsafe-inline'"

  response.headers.set('Content-Security-Policy', [
    "default-src 'self'",
    scriptSrc,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https:",
    "font-src 'self' data:",
    `connect-src ${connectSrc}`,
    "worker-src 'self' blob:",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "object-src 'none'",
    "form-action 'self'",
  ].join('; '))

  return sanitizeResponse(response)
})

export const config = {
  matcher: ['/((?!.+\\.[\\w]+$|_next).*)', '/', '/(api|trpc)(.*)'],
};
