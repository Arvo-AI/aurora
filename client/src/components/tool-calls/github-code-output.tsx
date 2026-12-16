"use client"

/**
 * What a `github_code` call found, as a person reads it: what was searched,
 * then each match as a link to that line at the commit that was read.
 */

import * as React from "react"

type Match = { path?: string; line?: number; text?: string } | string

interface RepoAnswer {
  repo?: string
  status?: string
  note?: string
  link?: string
  matches?: Match[]
}

interface Answer extends RepoAnswer {
  error?: string
  summary?: string
  warning?: string
  repos?: RepoAnswer[]
  path?: string
  content?: string
}

// The server sends one link per repository with the path and line left open.
// Only an https address is ever made into a link.
function lineUrl(pattern: string | undefined, path: string, line?: number): string | null {
  if (!pattern?.startsWith("https://")) return null
  const encoded = path.split("/").map(encodeURIComponent).join("/")
  const withPath = pattern.replace("<path>", encoded)
  return line ? withPath.replace("<line>", String(line)) : withPath.replace(/#L<line>$/, "")
}

// `find_in_file` answers with "L12: text"; a search answers with objects.
function asMatch(match: Match, path?: string): { path: string; line?: number; text: string } {
  if (typeof match !== "string") return { path: match.path || path || "", line: match.line, text: match.text || "" }
  const found = /^L(\d+): ([\s\S]*)$/.exec(match)
  return found ? { path: path || "", line: Number(found[1]), text: found[2] } : { path: path || "", text: match }
}

const muted = "text-xs text-gray-600 dark:text-gray-400"

function Matches({ answer, path }: Readonly<{ answer: RepoAnswer; path?: string }>) {
  if (!answer.matches?.length) return null
  return (
    <ul className="mt-1 space-y-1">
      {answer.matches.map((raw, index) => {
        const match = asMatch(raw, path)
        const where = match.line ? `${match.path}:${match.line}` : match.path
        const url = lineUrl(answer.link, match.path, match.line)
        return (
          <li key={`${where}-${index}`} className="text-xs leading-relaxed">
            {url ? (
              <a href={url} target="_blank" rel="noopener noreferrer" className="text-blue-600 dark:text-blue-400 hover:underline break-all">
                {where}
              </a>
            ) : (
              <span className="text-gray-700 dark:text-gray-300 break-all">{where}</span>
            )}
            <code className="ml-2 text-gray-700 dark:text-gray-300 whitespace-pre-wrap break-all">{match.text}</code>
          </li>
        )
      })}
    </ul>
  )
}

export function isGithubCodeAnswer(toolName: string, parsed: unknown): parsed is Answer {
  return toolName === "github_code" && !!parsed && typeof parsed === "object" && !Array.isArray(parsed)
}

export function GithubCodeOutput({ answer }: Readonly<{ answer: Answer }>): JSX.Element {
  if (answer.error) {
    return <div className="text-xs text-red-600 dark:text-red-400">{answer.error}</div>
  }
  // One file read: say where it is, then the text as it was returned.
  if (typeof answer.content === "string") {
    const url = lineUrl(answer.link, answer.path || "")
    return (
      <div>
        <div className={muted}>
          {answer.repo}{" "}
          {url ? (
            <a href={url} target="_blank" rel="noopener noreferrer" className="text-blue-600 dark:text-blue-400 hover:underline break-all">{answer.path}</a>
          ) : answer.path}
        </div>
        <pre className="mt-2 text-gray-700 dark:text-gray-300 text-xs leading-relaxed whitespace-pre-wrap">{answer.content}</pre>
      </div>
    )
  }
  const repos = answer.repos || [answer]
  return (
    <div className="space-y-3">
      {answer.summary && <div className="text-xs font-medium text-gray-800 dark:text-gray-200">{answer.summary}</div>}
      {answer.warning && <div className="text-xs text-amber-700 dark:text-amber-400">{answer.warning}</div>}
      {repos.map((repo, index) => (
        <div key={`${repo.repo}-${index}`}>
          {answer.repos && <div className="text-xs font-medium text-gray-800 dark:text-gray-200">{repo.repo}</div>}
          {repo.note && <div className={muted}>{repo.note}</div>}
          <Matches answer={repo} path={answer.path} />
        </div>
      ))}
    </div>
  )
}
