"use client"

import { useState, Suspense, useRef, useEffect } from "react"
import { signIn, useSession, signOut } from "next-auth/react"
import { useRouter, useSearchParams } from "next/navigation"
import Link from "next/link"
import Image from "next/image"
import dynamic from "next/dynamic"
import { useDarkPageBackground } from "@/hooks/useDarkPageBackground"
import { usePasswordReset, usePasswordResetAvailable } from "@/hooks/usePasswordReset"
import { ForgotPasswordPanel, ResetPasswordPanel } from "./PasswordResetPanels"
import { SLACK_HANDOFF_MIN_MS, SlackHandoffPanel, ContinueWithSlack, AddAuroraToSlack, useSlackSignInAvailable, SLACK_ERRORS, SLACK_RESUME_KEY, resumeSlackConnect } from "./SlackSignIn"
import { resumeGithubClaim, stashGithubClaim } from "@/app/sign-in/githubClaim"
import { GithubPendingInstall } from "@/app/sign-in/GithubPendingInstall"

const AuroraShader = dynamic(() => import('@/app/components/AuroraShader'), { ssr: false })

type AuthMode = "signin" | "signup" | "verify-email" | "change-password" | "forgot-password" | "reset-password" | "sso"

const taglines: Record<AuthMode, { line1: string; line2: string; desc: string }> = {
  "signin": {
    line1: "The small hours belong to the sky,",
    line2: "We\u2019ll see to the rest.",
    desc: "AI-powered root cause analysis and remediation for modern infrastructure teams.",
  },
  "signup": {
    line1: "The night belongs to the sky,",
    line2: "We\u2019ll keep the watch.",
    desc: "Get your team up and running in minutes. Free tier includes 20 incidents per month.",
  },
  "verify-email": {
    line1: "Almost there,",
    line2: "Just one more step.",
    desc: "Check your inbox for a verification code to confirm your email address.",
  },
  "change-password": {
    line1: "New credentials,",
    line2: "Fresh start.",
    desc: "Your account was created by an admin. Please choose a new password to continue.",
  },
  "forgot-password": {
    line1: "Locked out happens,",
    line2: "We\u2019ll get you back in.",
    desc: "Enter your email and we\u2019ll send you a code to reset your password.",
  },
  "reset-password": {
    line1: "One code away,",
    line2: "From getting back in.",
    desc: "Enter the code we emailed you and choose a new password.",
  },
  "sso": {
    line1: "One identity,",
    line2: "Every door.",
    desc: "Sign in with your company's identity provider.",
  },
}

// Set by the backend SAML callback as ?error=sso_<code>. Fixed strings only —
// the query param picks a message, it is never rendered itself.
const SSO_ERRORS: Record<string, string> = {
  sso_not_configured: "Single sign-on isn't set up for this organization.",
  sso_expired: "Your sign-in attempt expired. Please try again.",
  sso_invalid_response: "Your identity provider's response couldn't be verified. Contact your administrator.",
  sso_domain_not_allowed: "Your email domain isn't allowed for this organization's single sign-on.",
  sso_account_in_other_org: "This email already belongs to a different Aurora organization. Contact support to move it.",
  sso_identity_mismatch: "This Aurora account is linked to a different identity. Contact your administrator.",
  sso_missing_email: "Your identity provider didn't send an email address. Contact your administrator.",
  sso_missing_subject: "Your identity provider didn't send a user identifier. Contact your administrator.",
  sso_not_provisioned: "Your organization manages Aurora access through its identity provider, and you aren't assigned to Aurora there. If you had access before, it has been removed. Ask your IT administrator to assign you.",
  sso_internal: "Something went wrong during single sign-on. Please try again.",
  // Not from the SAML callback: the chat sends a person here when their account is removed while it is open.
  account_removed: "Your account was removed from this organization, so you were signed out. If you didn't expect this, ask an admin of your organization.",
}

const QUERY_ERRORS: Record<string, string> = {
  // GitHub email already has an (unlinked) Aurora account — sign in normally instead
  account_exists: "Your GitHub email already has an Aurora account. Sign in below and we'll finish connecting GitHub.",
  github_signup_expired: "That GitHub install link expired or was already used. Sign in below, or install Aurora again from GitHub.",
  ...SSO_ERRORS,
  ...SLACK_ERRORS,
}

// ?notice=<code>: informational, not an error. Fixed strings only.
const QUERY_NOTICES: Record<string, string> = {
  github_install_requested: "Your request to install Aurora was sent to your GitHub organization's owners. When one of them approves it, their install sets up Aurora for your organization and they can invite you. Already have an account? Sign in below.",
}

function errorFromQuery(code: string | null): string | null {
  return code && Object.hasOwn(QUERY_ERRORS, code) ? QUERY_ERRORS[code] : null
}

// Shown wherever we tell the user a code is on its way. Transactional code
// emails are routinely spam-filtered, and a user who never finds the code reads
// it as a broken product rather than a misplaced email.
const SPAM_FOLDER_HINT = "Don't see it? Check your spam or junk folder."

const AUTH_MODES = ["signup", "verify-email", "change-password", "forgot-password", "reset-password", "sso"] as const

function getInitialMode(searchParams: URLSearchParams): AuthMode {
  const mode = searchParams.get("mode")
  // Anything unrecognized (or absent) lands on sign-in rather than a blank panel.
  return AUTH_MODES.find((m) => m === mode) ?? "signin"
}

// Where a redeemed one-time login lands, by the flow that minted it.
function handoffDestination(via: string | null, slackAuth: string | null): string {
  if (via === "slack") return `/onboarding/slack?slack_auth=${slackAuth === "failed" ? "failed" : "success"}`
  if (via === "slack_join") return "/onboarding/slack?joined=1"
  if (via === "sso" || via === "slack_signin") return "/"
  return "/connectors?installed=github"
}

// Same-origin paths only — "//host" is protocol-relative and would leave the app.
function safeCallbackUrl(raw: string | null): string {
  return raw?.startsWith("/") && !raw.startsWith("//") ? raw : "/"
}

// Someone who signs up from the aurora CLI's claim link goes back to it, not
// to connector onboarding: claiming the laptop's workspace is why they came.
const AFTER_SIGNUP_KEY = "aurora_after_signup"
function claimReturnUrl(raw: string | null): string | null {
  const url = safeCallbackUrl(raw)
  return url.startsWith("/laptop/claim") ? url : null
}

function AuthPage() {
  const router = useRouter()
  const searchParams = useSearchParams()
  const { data: session, update } = useSession()
  const callbackUrl = safeCallbackUrl(searchParams.get("callbackUrl"))

  const [mode, setMode] = useState<AuthMode>(() => getInitialMode(searchParams))
  const [formVisible, setFormVisible] = useState(true)
  const [taglineVisible, setTaglineVisible] = useState(true)
  const [email, setEmail] = useState("")
  const [password, setPassword] = useState("")
  const [confirmPassword, setConfirmPassword] = useState("")
  const [name, setName] = useState("")
  const [orgName, setOrgName] = useState("")
  const [error, setError] = useState("")
  const [isLoading, setIsLoading] = useState(false)
  const switching = useRef(false)

  // Verify-email state
  const [code, setCode] = useState("")
  const [resendCooldown, setResendCooldown] = useState(0)
  const [isResending, setIsResending] = useState(false)
  const [verified, setVerified] = useState(false)

  // Change-password state
  const [currentPassword, setCurrentPassword] = useState("")
  const [newPassword, setNewPassword] = useState("")
  const [confirmNewPassword, setConfirmNewPassword] = useState("")

  // Forgot/reset-password state. The flow itself lives in usePasswordReset so
  // this component stays a set of panels; email + password fields stay here
  // because sign-in and change-password share them.
  const [notice, setNotice] = useState("")
  // Probed only once the user is actually in the flow, so a plain sign-in visit
  // doesn't pay for the request.
  const resetAvailable = usePasswordResetAvailable(
    mode === "forgot-password" || mode === "reset-password"
  )
  const {
    resetCode, setResetCode, resetSent, resetComplete,
    isSubmitting: isResetSubmitting, isResending: isResendingReset,
    requestCode, submitReset, resendCode: handleResendReset,
  } = usePasswordReset({
    email,
    newPassword,
    confirmNewPassword,
    setError,
    setNotice,
    startCooldown: () => setResendCooldown(60),
    // Wrapped in an arrow so switchMode is looked up when the callback fires,
    // not at hook-call time — it is declared below this point.
    onCodeSent: () => switchMode("reset-password", true),
    onResetComplete: (signedIn) => {
      // Signed in with the new password — go where they were headed.
      if (signedIn) {
        setTimeout(() => { router.push(callbackUrl); router.refresh() }, 800)
        return
      }
      // Password did change; only the follow-up sign-in failed.
      setNotice("Password reset. Please sign in with your new password.")
      setTimeout(() => switchMode("signin", true), 1200)
    },
  })

  useDarkPageBackground()

  useEffect(() => {
    const target = getInitialMode(searchParams)
    if (target !== mode && !switching.current) switchMode(target)
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams])

  // One-click GitHub signup handoff: the backend redirects here with a
  // one-time token after provisioning the account. Redeem it silently and
  // land the user in the app — no form. The token is burned server-side on
  // first use, so a stale/replayed URL just falls through to the form.
  // While it runs the form is replaced by a "setting up" panel — showing a
  // login form to someone who just installed the App reads as "log in
  // again". The panel stays up through the redirect; only a failure
  // reveals the form (with the reason).
  // SSO logins reuse the same handoff; they land on the app, not GitHub setup.
  const slackSignIn = useSlackSignInAvailable(mode === "signin")
  const handoffAttempted = useRef(false)
  const [handoffInFlight, setHandoffInFlight] = useState(false)
  // Read once: the redeem strips these from the URL, and the panel copy must
  // not flip to another flow's text while the browser is navigating away.
  const [handoffVia] = useState(() => searchParams.get("via"))
  const [handoffSlackAuth] = useState(() => searchParams.get("slack_auth"))
  // A brand-new GitHub installer, account not created yet (see GithubPendingInstall).
  const [githubPending] = useState(() => {
    const token = searchParams.get("gh_new")
    return token ? { token, linkTicket: searchParams.get("gh_link") } : null
  })
  const isSsoHandoff = handoffVia === "sso"
  const isSlackHandoff = handoffVia?.startsWith("slack") ?? false
  useEffect(() => {
    const handoffToken = searchParams.get("handoff")
    if (!handoffToken || handoffAttempted.current) return
    handoffAttempted.current = true
    setHandoffInFlight(true)
    setIsLoading(true)
    ;(async () => {
      try {
        const panelShown = isSlackHandoff
          ? new Promise((resolve) => setTimeout(resolve, SLACK_HANDOFF_MIN_MS))
          : Promise.resolve()
        const result = await signIn("handoff", { token: handoffToken, redirect: false })
        if (result?.ok) {
          await panelShown
          // A pending GitHub link from this tab finishes before navigating.
          const claim = await resumeGithubClaim()
          if (claim.status === "linked") return
          if (claim.status === "failed") {
            setHandoffInFlight(false)
            setError(claim.message)
            return
          }
          globalThis.location.href = handoffDestination(handoffVia, handoffSlackAuth)
        } else {
          setHandoffInFlight(false)
          setError("This sign-in link has expired. Please sign in below.")
        }
      } catch {
        setHandoffInFlight(false)
        setError("An error occurred. Please try again.")
      } finally {
        const url = new URL(globalThis.location.href)
        url.searchParams.delete("handoff")
        url.searchParams.delete("via")
        url.searchParams.delete("slack_auth")
        globalThis.history.replaceState(null, "", url.toString())
        setIsLoading(false)
      }
    })()
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams])

  // ?error=<code> from the GitHub signup or SAML callbacks.
  useEffect(() => {
    const code = searchParams.get("error")
    const message = errorFromQuery(code)
    if (message) setError(message)
    // An SSO refusal has been shown; take it out of the address. Left there, a
    // password sign-in from this page reports it as its own failure, because
    // signIn() reads ?error= from the URL it returns to.
    if (code && Object.hasOwn(SSO_ERRORS, code)) {
      const url = new URL(globalThis.location.href)
      url.searchParams.delete("error")
      globalThis.history.replaceState(null, "", url.toString())
    }
    // Their email already had an account: finish the Slack install right after they sign in.
    if (code === "slack_account_exists") sessionStorage.setItem(SLACK_RESUME_KEY, "1")
    // Their GitHub email already had an account: link the install right after they sign in.
    if (code === "account_exists") {
      stashGithubClaim(searchParams.get("gh_claim"))
      const url = new URL(globalThis.location.href)
      url.searchParams.delete("gh_claim")
      globalThis.history.replaceState(null, "", url.toString())
    }
    const noticeCode = searchParams.get("notice")
    if (noticeCode && Object.hasOwn(QUERY_NOTICES, noticeCode)) setNotice(QUERY_NOTICES[noticeCode])
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams])

  // Already signed in when GitHub sent them here: link the install straight away.
  // A handoff redeems the claim itself before it navigates.
  useEffect(() => {
    if (!session?.user || handoffAttempted.current) return
    void resumeGithubClaim().then((claim) => {
      if (claim.status === "failed") setError(claim.message)
    })
  }, [session?.user])

  useEffect(() => {
    if (resendCooldown <= 0) return
    const t = setTimeout(() => setResendCooldown(resendCooldown - 1), 1000)
    return () => clearTimeout(t)
  }, [resendCooldown])

  // keepNotice: the forgot/reset steps set a confirmation message *and* move to
  // the next panel, and that message is the only feedback the user gets — the
  // default clear would wipe it in the same render.
  const switchMode = (newMode: AuthMode, keepNotice = false) => {
    if (switching.current) return
    switching.current = true
    setError("")
    if (!keepNotice) setNotice("")
    setFormVisible(false)
    setTaglineVisible(false)
    const url = new URL(globalThis.location.href)
    if (newMode === "signin") url.searchParams.delete("mode")
    else url.searchParams.set("mode", newMode)
    globalThis.history.replaceState(null, "", url.toString())
    setTimeout(() => {
      setMode(newMode)
      setTimeout(() => {
        setFormVisible(true)
        setTaglineVisible(true)
        switching.current = false
      }, 50)
    }, 250)
  }

  const handleSignIn = async (e: React.FormEvent) => {
    e.preventDefault()
    setError("")
    setIsLoading(true)
    try {
      // Sent as typed: the backend lowercases for the lookup, and its
      // exact-case tie-break can only order legacy duplicates correctly if the
      // original capitalization survives the round trip.
      const result = await signIn("credentials", { email, password, redirect: false })
      // Right password, but the org only allows SSO — send them there
      if (result?.code === "sso_required") {
        switchMode("sso")
        setError("Your organization requires single sign-on. Continue with SSO below.")
      } else if (result?.error) {
        setError("Invalid email or password")
      } else if (result?.ok) {
        if (await resumeSlackConnect()) return
        const claim = await resumeGithubClaim()
        if (claim.status === "linked") return
        if (claim.status === "failed") {
          setError(claim.message)
          return
        }
        router.push(callbackUrl)
        router.refresh()
      }
    } catch {
      setError("An error occurred. Please try again.")
    } finally {
      setIsLoading(false)
    }
  }

  const handleSso = async (e: React.FormEvent) => {
    e.preventDefault()
    setError("")
    setIsLoading(true)
    try {
      const res = await fetch("/api/auth/sso-discover", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email }),
      })
      const data = await res.json().catch(() => ({}))
      if (res.ok && typeof data.loginUrl === "string") {
        // Full navigation: the IdP round trip happens outside this app
        globalThis.location.href = data.loginUrl
        return
      }
      setError(res.status === 404 ? "Single sign-on isn't set up for this email domain." : "Couldn't start single sign-on. Please try again.")
      setIsLoading(false)
    } catch {
      setError("An error occurred. Please try again.")
      setIsLoading(false)
    }
  }

  const handleSignUp = async (e: React.FormEvent) => {
    e.preventDefault()
    setError("")
    if (password !== confirmPassword) { setError("Passwords do not match"); return }
    if (password.length < 8) { setError("Password must be at least 8 characters"); return }
    if (!orgName.trim()) { setError("Organization name is required"); return }
    if (orgName.trim().length > 100) { setError("Organization name must be 100 characters or less"); return }
    if (!/^[\w\s\-.,'&()]+$/u.test(orgName.trim())) {
      setError("Organization name can only contain letters, numbers, spaces, hyphens, periods, commas, apostrophes, ampersands, and parentheses")
      return
    }
    setIsLoading(true)
    try {
      const response = await fetch('/api/auth/register', {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password, name, org_name: orgName.trim() })
      })
      if (!response.ok) {
        const data = await response.json()
        setError(data.error || "Registration failed")
        return
      }
      const result = await signIn("credentials", { email, password, redirect: false })
      if (result?.ok) {
        sessionStorage.removeItem("aurora_onboarding_state")
        sessionStorage.removeItem("aurora_onboarding_queue")
        const claimReturn = claimReturnUrl(callbackUrl)
        if (claimReturn) {
          // Kept for the path that verifies the email first.
          sessionStorage.setItem(AFTER_SIGNUP_KEY, claimReturn)
        } else {
          sessionStorage.setItem("aurora_needs_onboarding", "true")
        }
        const updated = await update()
        if (updated?.user?.emailVerified) {
          sessionStorage.removeItem(AFTER_SIGNUP_KEY)
          router.push(claimReturn || "/onboarding")
        } else {
          switchMode("verify-email")
        }
      } else {
        setError("Registration successful but sign-in failed. Please sign in manually.")
      }
    } catch {
      setError("An error occurred. Please try again.")
    } finally {
      setIsLoading(false)
    }
  }

  const handleVerify = async () => {
    if (code.length !== 6) { setError("Please enter a valid 6-digit code"); return }
    setIsLoading(true)
    try {
      const res = await fetch("/api/auth/verify-email", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code }),
      })
      const data = await res.json()
      if (!res.ok && data.error !== "Email already verified") {
        setError(data.error || "Verification failed")
        return
      }
      setVerified(true)
      // The signed session still says "not verified" until it is refreshed, and the
      // page gate reads the session, so refresh it before leaving this page.
      await update()
      const dest = claimReturnUrl(sessionStorage.getItem(AFTER_SIGNUP_KEY))
        || (sessionStorage.getItem("aurora_needs_onboarding") ? "/onboarding" : "/")
      sessionStorage.removeItem(AFTER_SIGNUP_KEY)
      sessionStorage.removeItem("aurora_needs_onboarding")
      setTimeout(() => router.push(dest), 800)
    } catch {
      setError("An error occurred. Please try again.")
    } finally {
      setIsLoading(false)
    }
  }

  const handleResend = async () => {
    setIsResending(true)
    setError("")
    try {
      const res = await fetch("/api/auth/resend-verification", { method: "POST" })
      const data = await res.json()
      if (!res.ok) { setError(data.error || "Failed to resend code"); return }
      setResendCooldown(60)
    } catch {
      setError("Failed to resend code")
    } finally {
      setIsResending(false)
    }
  }

  const handleChangePassword = async (e: React.FormEvent) => {
    e.preventDefault()
    setError("")
    if (newPassword.length < 8) { setError("New password must be at least 8 characters"); return }
    if (newPassword !== confirmNewPassword) { setError("Passwords do not match"); return }
    if (newPassword === currentPassword) { setError("New password must be different from your current password"); return }
    setIsLoading(true)
    try {
      const response = await fetch("/api/auth/change-password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ currentPassword, newPassword }),
      })
      const data = await response.json()
      if (!response.ok) { setError(data.error || "Failed to change password"); return }
      const userEmail = session?.user?.email
      if (!userEmail) { setError("Session expired. Please sign in again."); return }
      const result = await signIn("credentials", { email: userEmail, password: newPassword, redirect: false })
      if (result?.ok) {
        const updated = await update()
        if (updated?.user?.emailVerified) {
          router.push("/")
        } else {
          switchMode("verify-email")
        }
      } else {
        setError("Password changed but re-authentication failed. Please sign in again.")
      }
    } catch {
      setError("An error occurred. Please try again.")
    } finally {
      setIsLoading(false)
    }
  }

  const handleForgotPassword = async (e: React.FormEvent) => {
    e.preventDefault()
    await requestCode()
  }

  const handleResetPassword = async (e: React.FormEvent) => {
    e.preventDefault()
    await submitReset()
  }

  const tagline = taglines[mode]
  let resendLabel = "Resend code"
  // Shared by the verify-email and reset panels; either one can be in flight.
  if (isResending || isResendingReset) resendLabel = "Resending..."
  else if (resendCooldown > 0) resendLabel = `Resend in ${resendCooldown}s`

  return (
    <div className="flex h-screen bg-[#0a0a0a] relative overflow-hidden">
      <div className="absolute inset-0 overflow-hidden">
        <AuroraShader className="absolute inset-0 w-full h-full blur-[8px]" />
        <div className="absolute inset-0 bg-black/30" />
        <div className="absolute inset-0" style={{ background: 'linear-gradient(to bottom, transparent 0%, transparent 35%, rgba(0,0,0,0.35) 65%, rgba(0,0,0,0.7) 100%)' }} />
      </div>

      {/* Left panel */}
      <div className="hidden lg:flex lg:w-[55%] flex-col justify-between p-16 relative overflow-hidden">
        <div className="relative z-10">
          <div className="flex items-center gap-6">
            <Image src="/arvologo.png" alt="Aurora" width={80} height={80} className="rounded-2xl" />
            <div>
              <span className="text-white font-bold text-5xl tracking-tight">Aurora</span>
              <span className="text-white/40 text-xl ml-3 font-medium">by Arvo AI</span>
            </div>
          </div>
        </div>

        <div className="relative z-10 max-w-lg">
          <div className={`transition-all duration-250 ease-in-out ${taglineVisible ? 'opacity-100 translate-y-0' : 'opacity-0 -translate-y-2'}`}>
            <h1 className="text-5xl font-bold text-white leading-[1.15] tracking-tight">
              <span className="block whitespace-nowrap italic font-normal" style={{ fontFamily: 'Georgia, "Times New Roman", serif' }}>
                {tagline.line1}
              </span>
              <span className="block whitespace-nowrap text-transparent bg-clip-text bg-gradient-to-r from-[#7dd3fc] via-[#a78bfa] to-[#f472b6]">
                {tagline.line2}
              </span>
            </h1>
            <p className="text-white/50 text-xl leading-relaxed mt-6">{tagline.desc}</p>
          </div>
        </div>

        {mode === "signin" || mode === "signup" ? (
          <div className="relative z-10 space-y-5">
            <p className="text-white/25 text-xs uppercase tracking-[0.2em] font-medium">Trusted by</p>
            <div className="flex items-center gap-x-8 gap-y-3 flex-wrap h-8">
              <Image src="/google-logo-nobg.png" alt="Google" width={72} height={24} className="opacity-40 brightness-0 invert object-contain h-5 w-auto" priority />
              <Image src="/imedpharma-nobg.png" alt="I-MED Pharma" width={100} height={24} className="opacity-40 brightness-0 invert object-contain h-5 w-auto" priority />
              <Image src="/harbor-fab-nobg.png" alt="Harbor Fab" width={80} height={24} className="opacity-40 brightness-0 invert object-contain h-5 w-auto" priority />
              <Image src="/guzzonanoresearch-nobg.png" alt="Guzzo Nano Research" width={80} height={24} className="opacity-40 brightness-0 invert object-contain h-5 w-auto" priority />
              <Image src="/canoe-nobg.png" alt="Canoe Interpretation" width={80} height={24} className="opacity-40 brightness-0 invert object-contain h-5 w-auto" priority />
            </div>
            <div className="flex items-center gap-2 mt-4">
              <p className="text-white/20 text-xs">Backed by</p>
              <span className="text-white/40 text-xs font-medium">Panache Ventures</span>
              <span className="text-white/20">&middot;</span>
              <span className="text-white/40 text-xs font-medium">Front Row Ventures</span>
            </div>
          </div>
        ) : (
          <div className="relative z-10" />
        )}
      </div>

      {/* Right panel */}
      <div className="w-full lg:w-[45%] flex items-center justify-center p-8 bg-[#0a0a0a]/80 backdrop-blur-sm relative overflow-y-auto hide-scrollbar">
        <div className="w-full max-w-[360px]">
          <div className="lg:hidden flex flex-col items-center gap-3 mb-8">
            <Image src="/arvologo.png" alt="Aurora" width={48} height={48} className="rounded-xl" />
            <div className="text-center">
              <span className="text-white font-bold text-xl">Aurora</span>
              <p className="text-[#555] text-xs mt-1">by Arvo AI</p>
            </div>
          </div>

          {githubPending && (
            <GithubPendingInstall token={githubPending.token} linkTicket={githubPending.linkTicket} />
          )}

          {handoffInFlight && isSlackHandoff && <SlackHandoffPanel via={handoffVia} />}

          {handoffInFlight && !isSlackHandoff && (
            <div className="space-y-8" aria-live="polite">
              <div>
                <h2 className="text-2xl font-semibold text-white">{isSsoHandoff ? "Signing you in" : "Setting up your account"}</h2>
                <p className="mt-2 text-[#888] text-sm">{isSsoHandoff ? "Your identity provider confirmed who you are." : "GitHub is connected. Creating your workspace and enrolling the repositories you selected."}</p>
              </div>
              <div className="flex items-center gap-3 text-white/70 text-sm">
                <svg className="animate-spin h-5 w-5" viewBox="0 0 24 24"><circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none" /><path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" /></svg>
                Signing you in…
              </div>
            </div>
          )}

          <div className={`${handoffInFlight || githubPending ? 'hidden' : ''} transition-opacity duration-300 ease-in-out ${formVisible ? 'opacity-100' : 'opacity-0'}`}>
            {mode === 'signin' && (
              <div className="space-y-8">
                <div>
                  <h2 className="text-2xl font-semibold text-white">Sign in</h2>
                  <p className="mt-2 text-[#888] text-sm">Welcome back. Enter your credentials to continue.</p>
                </div>
                <form className="space-y-4" onSubmit={handleSignIn}>
                  <div className="space-y-3">
                    <div>
                      <label htmlFor="signin-email" className="block text-xs font-medium text-[#888] mb-1.5">Email</label>
                      <input id="signin-email" type="email" autoComplete="email" autoCapitalize="none" autoCorrect="off" spellCheck={false} required value={email} onChange={(e) => setEmail(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="you@company.com" disabled={isLoading} />
                    </div>
                    <div>
                      <label htmlFor="signin-password" className="block text-xs font-medium text-[#888] mb-1.5">Password</label>
                      <input id="signin-password" type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="Enter your password" disabled={isLoading} />
                    </div>
                  </div>
                  <div className="flex justify-end">
                    <button type="button" onClick={() => switchMode('forgot-password')} className="text-xs text-[#888] hover:text-white transition-colors">Forgot password?</button>
                  </div>
                  {error && <div className="rounded-lg bg-red-500/10 border border-red-500/20 px-4 py-3"><p className="text-sm text-red-400">{error}</p></div>}
                  {notice && !error && <div className="rounded-lg bg-white/[0.04] border border-white/[0.12] px-4 py-3"><p className="text-sm text-[#bbb]">{notice}</p></div>}
                  {searchParams.get("error") === "slack_workspace_not_connected" && <AddAuroraToSlack />}
                  <button type="submit" disabled={isLoading} className="w-full py-2.5 px-4 rounded-lg bg-white text-black text-sm font-medium hover:bg-white/90 focus:outline-none focus:ring-2 focus:ring-white/20 focus:ring-offset-2 focus:ring-offset-[#0a0a0a] disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-200">
                    {isLoading ? <span className="flex items-center justify-center gap-2"><svg className="animate-spin h-4 w-4" viewBox="0 0 24 24"><circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none" /><path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" /></svg>Signing in...</span> : "Sign in"}
                  </button>
                </form>
                <div className="space-y-2.5">
                  {slackSignIn && <ContinueWithSlack disabled={isLoading} />}
                  <button type="button" onClick={() => switchMode('sso')} disabled={isLoading} className="w-full py-2.5 px-4 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm font-medium hover:bg-white/[0.06] focus:outline-none focus:ring-2 focus:ring-white/10 disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-200">
                    Sign in with SSO
                  </button>
                </div>
                <p className="text-center text-sm text-[#555]">Don&apos;t have an account?{" "}<button onClick={() => switchMode('signup')} className="text-white/80 hover:text-white transition-colors">Sign up</button></p>
                <div className="pt-6 border-t border-white/[0.06]">
                  <p className="text-center text-xs text-[#444]">By signing in, you agree to our{" "}<Link href="/terms" className="text-[#666] hover:text-white/60 transition-colors">Terms</Link>{" "}and{" "}<Link href="/terms" className="text-[#666] hover:text-white/60 transition-colors">Privacy Policy</Link></p>
                </div>
              </div>
            )}

            {mode === 'sso' && (
              <div className="space-y-8">
                <div>
                  <h2 className="text-2xl font-semibold text-white">Sign in with SSO</h2>
                  <p className="mt-2 text-[#888] text-sm">Enter your work email and we&apos;ll send you to your company&apos;s sign-in page.</p>
                </div>
                <form className="space-y-4" onSubmit={handleSso}>
                  <div>
                    <label htmlFor="sso-email" className="block text-xs font-medium text-[#888] mb-1.5">Work email</label>
                    <input id="sso-email" type="email" autoComplete="email" autoCapitalize="none" autoCorrect="off" spellCheck={false} required value={email} onChange={(e) => setEmail(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="you@company.com" disabled={isLoading} />
                  </div>
                  {error && <div className="rounded-lg bg-red-500/10 border border-red-500/20 px-4 py-3"><p className="text-sm text-red-400">{error}</p></div>}
                  <button type="submit" disabled={isLoading} className="w-full py-2.5 px-4 rounded-lg bg-white text-black text-sm font-medium hover:bg-white/90 focus:outline-none focus:ring-2 focus:ring-white/20 focus:ring-offset-2 focus:ring-offset-[#0a0a0a] disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-200">
                    {isLoading ? "Redirecting..." : "Continue"}
                  </button>
                </form>
                <p className="text-center text-sm text-[#555]">
                  <button onClick={() => switchMode('signin')} className="text-white/80 hover:text-white transition-colors inline-flex items-center gap-1.5">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M19 12H5M12 19l-7-7 7-7" /></svg>
                    Back to password sign-in
                  </button>
                </p>
              </div>
            )}

            {mode === 'signup' && (
              <div className="space-y-6">
                <div>
                  <h2 className="text-2xl font-semibold text-white">Create your workspace</h2>
                  <p className="mt-2 text-[#888] text-sm">Set up your organization and start resolving incidents.</p>
                  <p className="mt-2 text-[#666] text-xs">We&apos;ll email you a 6-digit confirmation code. {SPAM_FOLDER_HINT}</p>
                </div>
                <form className="space-y-3" onSubmit={handleSignUp}>
                  <div>
                    <label htmlFor="org-name" className="block text-xs font-medium text-[#888] mb-1.5">Organization name</label>
                    <input id="org-name" type="text" required value={orgName} onChange={(e) => setOrgName(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="Acme Inc." disabled={isLoading} />
                  </div>
                  <div>
                    <label htmlFor="signup-name" className="block text-xs font-medium text-[#888] mb-1.5">Full name</label>
                    <input id="signup-name" type="text" autoComplete="name" required value={name} onChange={(e) => setName(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="Jane Smith" disabled={isLoading} />
                  </div>
                  <div>
                    <label htmlFor="signup-email" className="block text-xs font-medium text-[#888] mb-1.5">Work email</label>
                    <input id="signup-email" type="email" autoComplete="email" autoCapitalize="none" autoCorrect="off" spellCheck={false} required value={email} onChange={(e) => setEmail(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="jane@acme.com" disabled={isLoading} />
                  </div>
                  <div>
                    <label htmlFor="signup-password" className="block text-xs font-medium text-[#888] mb-1.5">Password</label>
                    <input id="signup-password" type="password" autoComplete="new-password" required value={password} onChange={(e) => setPassword(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="Min. 8 characters" disabled={isLoading} />
                  </div>
                  <div>
                    <label htmlFor="confirm-password" className="block text-xs font-medium text-[#888] mb-1.5">Confirm password</label>
                    <input id="confirm-password" type="password" autoComplete="new-password" required value={confirmPassword} onChange={(e) => setConfirmPassword(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="Confirm your password" disabled={isLoading} />
                  </div>
                  {error && <div className="rounded-lg bg-red-500/10 border border-red-500/20 px-4 py-3"><p className="text-sm text-red-400">{error}</p></div>}
                  <button type="submit" disabled={isLoading} className="w-full py-2.5 px-4 rounded-lg bg-white text-black text-sm font-medium hover:bg-white/90 focus:outline-none focus:ring-2 focus:ring-white/20 focus:ring-offset-2 focus:ring-offset-[#0a0a0a] disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-200 mt-2">
                    {isLoading ? <span className="flex items-center justify-center gap-2"><svg className="animate-spin h-4 w-4" viewBox="0 0 24 24"><circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none" /><path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" /></svg>Creating workspace...</span> : "Create workspace"}
                  </button>
                </form>
                <p className="text-center text-sm text-[#555]">Already have an account?{" "}<button onClick={() => switchMode('signin')} className="text-white/80 hover:text-white transition-colors">Sign in</button></p>
                <div className="pt-4 border-t border-white/[0.06]">
                  <p className="text-center text-xs text-[#444]">By creating an account, you agree to our{" "}<Link href="/terms" className="text-[#666] hover:text-white/60 transition-colors">Terms</Link>{" "}and{" "}<Link href="/terms" className="text-[#666] hover:text-white/60 transition-colors">Privacy Policy</Link></p>
                </div>
              </div>
            )}

            {mode === 'verify-email' && (
              <div className="space-y-8">
                <div>
                  <h2 className="text-2xl font-semibold text-white">Verify your email</h2>
                  <p className="mt-2 text-[#888] text-sm">Enter the 6-digit code sent to {session?.user?.email || "your email"}</p>
                  <p className="mt-2 text-[#666] text-xs">{SPAM_FOLDER_HINT}</p>
                </div>
                <div className="space-y-4">
                  <div>
                    <label htmlFor="verify-code" className="block text-xs font-medium text-[#888] mb-1.5">Verification code</label>
                    <input id="verify-code" type="text" inputMode="numeric" maxLength={6} value={code} onChange={(e) => setCode(e.target.value.replace(/\D/g, ""))} onKeyDown={(e) => e.key === "Enter" && handleVerify()} className={`w-full px-3.5 py-2.5 rounded-lg border text-center text-2xl font-mono tracking-widest placeholder:text-[#555] focus:outline-none focus:ring-2 transition-colors duration-300 ${verified ? 'border-green-500/40 bg-green-500/10 text-green-400 focus:ring-green-500/20' : 'border-white/[0.12] bg-white/[0.03] text-white focus:ring-white/10 focus:border-white/20'}`} placeholder="000000" disabled={isLoading || verified} autoFocus />
                  </div>
                  <div className="flex items-center justify-between text-xs">
                    <span className="text-[#555]">Code expires in 15 minutes</span>
                    <button type="button" onClick={handleResend} disabled={isResending || resendCooldown > 0} className="text-white/60 hover:text-white disabled:text-[#555] disabled:cursor-not-allowed transition-colors">
                      {resendLabel}
                    </button>
                  </div>
                  {error && !verified && <div className="rounded-lg bg-red-500/10 border border-red-500/20 px-4 py-3"><p className="text-sm text-red-400">{error}</p></div>}
                  <button type="button" onClick={handleVerify} disabled={isLoading || code.length !== 6 || verified} className="w-full py-2.5 px-4 rounded-lg bg-white text-black text-sm font-medium hover:bg-white/90 focus:outline-none focus:ring-2 focus:ring-white/20 focus:ring-offset-2 focus:ring-offset-[#0a0a0a] disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-200">
                    {isLoading ? <span className="flex items-center justify-center gap-2"><svg className="animate-spin h-4 w-4" viewBox="0 0 24 24"><circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none" /><path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" /></svg>Verifying...</span> : "Verify"}
                  </button>
                </div>
                <p className="text-center text-sm text-[#555]">
                  <button onClick={async () => { await signOut({ redirect: false }); switchMode('signin') }} className="text-white/80 hover:text-white transition-colors inline-flex items-center gap-1.5">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M19 12H5M12 19l-7-7 7-7" /></svg>
                    Back
                  </button>
                </p>
              </div>
            )}

            {mode === 'change-password' && (
              <div className="space-y-8">
                <div>
                  <h2 className="text-2xl font-semibold text-white">Set your password</h2>
                  <p className="mt-2 text-[#888] text-sm">Choose a new password to secure your account.</p>
                </div>
                <form className="space-y-4" onSubmit={handleChangePassword}>
                  <div className="space-y-3">
                    <div>
                      <label htmlFor="current-password" className="block text-xs font-medium text-[#888] mb-1.5">Current password</label>
                      <input id="current-password" type="password" autoComplete="current-password" required value={currentPassword} onChange={(e) => setCurrentPassword(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="Password given by admin" disabled={isLoading} />
                    </div>
                    <div>
                      <label htmlFor="new-password" className="block text-xs font-medium text-[#888] mb-1.5">New password</label>
                      <input id="new-password" type="password" autoComplete="new-password" required value={newPassword} onChange={(e) => setNewPassword(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="Min. 8 characters" disabled={isLoading} />
                    </div>
                    <div>
                      <label htmlFor="confirm-new-password" className="block text-xs font-medium text-[#888] mb-1.5">Confirm new password</label>
                      <input id="confirm-new-password" type="password" autoComplete="new-password" required value={confirmNewPassword} onChange={(e) => setConfirmNewPassword(e.target.value)} className="w-full px-3.5 py-2.5 rounded-lg border border-white/[0.12] bg-white/[0.03] text-white text-sm placeholder:text-[#555] focus:outline-none focus:ring-2 focus:ring-white/10 focus:border-white/20" placeholder="Confirm your new password" disabled={isLoading} />
                    </div>
                  </div>
                  {error && <div className="rounded-lg bg-red-500/10 border border-red-500/20 px-4 py-3"><p className="text-sm text-red-400">{error}</p></div>}
                  <button type="submit" disabled={isLoading} className="w-full py-2.5 px-4 rounded-lg bg-white text-black text-sm font-medium hover:bg-white/90 focus:outline-none focus:ring-2 focus:ring-white/20 focus:ring-offset-2 focus:ring-offset-[#0a0a0a] disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-200">
                    {isLoading ? <span className="flex items-center justify-center gap-2"><svg className="animate-spin h-4 w-4" viewBox="0 0 24 24"><circle className="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" strokeWidth="4" fill="none" /><path className="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z" /></svg>Updating...</span> : "Set new password"}
                  </button>
                </form>
              </div>
            )}

            {mode === 'forgot-password' && (
              <ForgotPasswordPanel
                email={email}
                setEmail={setEmail}
                error={error}
                isSubmitting={isResetSubmitting}
                spamHint={SPAM_FOLDER_HINT}
                resetAvailable={resetAvailable}
                onSubmit={handleForgotPassword}
                onBack={() => switchMode('signin')}
              />
            )}

            {mode === 'reset-password' && (
              <ResetPasswordPanel
                email={email}
                setEmail={setEmail}
                resetCode={resetCode}
                setResetCode={setResetCode}
                newPassword={newPassword}
                setNewPassword={setNewPassword}
                confirmNewPassword={confirmNewPassword}
                setConfirmNewPassword={setConfirmNewPassword}
                resetSent={resetSent}
                resetComplete={resetComplete}
                isSubmitting={isResetSubmitting}
                resendDisabled={isResendingReset || isResetSubmitting || resendCooldown > 0 || resetComplete}
                resendLabel={resendLabel}
                error={error}
                notice={notice}
                spamHint={SPAM_FOLDER_HINT}
                resetAvailable={resetAvailable}
                onSubmit={handleResetPassword}
                onResend={handleResendReset}
                onBack={() => switchMode('signin')}
              />
            )}
          </div>
        </div>
      </div>
    </div>
  )
}

export default function SignInPage() {
  return (
    <Suspense fallback={
      <div className="flex items-center justify-center min-h-screen bg-[#0a0a0a]">
        <div className="w-6 h-6 border-2 border-white/20 border-t-white/80 rounded-full animate-spin" />
      </div>
    }>
      <AuthPage />
    </Suspense>
  )
}
