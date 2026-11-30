"use client"

import { useEffect, useState } from "react"
import { Monitor, Moon, Sun } from "lucide-react"
import { useTheme } from "next-themes"

const OPTIONS = [
  { value: "light", label: "Light", icon: Sun },
  { value: "dark", label: "Dark", icon: Moon },
  { value: "system", label: "System", icon: Monitor },
] as const

/** Light, dark, or whatever the computer is set to. The choice is remembered on this device. */
export function ThemeSwitch() {
  const { theme, setTheme } = useTheme()
  // The saved choice is only known in the browser: show none as selected until then.
  const [mounted, setMounted] = useState(false)
  useEffect(() => setMounted(true), [])

  return (
    <div role="group" aria-label="Theme" className="inline-flex shrink-0 items-center gap-0.5 rounded-md border border-border p-0.5">
      {OPTIONS.map(({ value, label, icon: Icon }) => {
        const selected = mounted && theme === value
        return (
          <button
            key={value}
            type="button"
            aria-pressed={selected}
            aria-label={`${label} theme`}
            onClick={() => setTheme(value)}
            className={`flex items-center justify-center gap-1.5 rounded px-2.5 py-1.5 text-sm transition-colors ${
              selected ? "bg-muted text-foreground" : "text-muted-foreground hover:text-foreground"
            }`}
          >
            <Icon className="h-3.5 w-3.5" />
            {label}
          </button>
        )
      })}
    </div>
  )
}
