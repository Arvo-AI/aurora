// Tells the person, not the agent.
//
// Outside Claude Code no harness lets a background process make the model
// speak: the agent only learns of a finding on its next turn. So when a
// finding lands there, the laptop itself says so, and the agent has the report
// ready when the person asks.

import { execFile } from 'node:child_process';
import os from 'node:os';
import { gist } from './findings.js';

const clean = (text, limit) => {
  // eslint-disable-next-line no-control-regex
  const flat = String(text || '').replace(/[\u0000-\u001f\u007f]+/g, ' ').replace(/\s+/g, ' ').trim();
  return flat.length > limit ? `${flat.slice(0, limit - 3).trimEnd()}...` : flat;
};

// An AppleScript string literal. The text comes from a report, so nothing in
// it may end the string early.
const quoted = (text) => `"${text.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;

export function notification(finding) {
  const { cause } = gist(finding.summary);
  const where = finding.service || finding.title || 'production';
  return {
    title: 'Aurora found a root cause',
    subtitle: clean(`${where}${finding.severity ? ` (${finding.severity})` : ''}`, 80),
    message: `${clean(cause || finding.title, 170)} Ask your coding agent what Aurora found.`,
  };
}

// Resolves true when the notification was handed to the system. Never throws.
export function desktop(note, { platform = os.platform(), run = execFile, env = process.env } = {}) {
  return new Promise((resolve) => {
    if (env.AURORA_NO_NOTIFY) { resolve(false); return; }
    let file;
    let args;
    if (platform === 'darwin') {
      file = '/usr/bin/osascript';
      args = ['-e', `display notification ${quoted(note.message)} with title ${quoted(note.title)} subtitle ${quoted(note.subtitle)}`];
    } else if (platform === 'linux') {
      file = 'notify-send';
      args = ['--app-name=Aurora', `${note.title}: ${note.subtitle}`, note.message];
    } else {
      resolve(false);
      return;
    }
    try {
      run(file, args, { timeout: 5000 }, (error) => resolve(!error));
    } catch {
      resolve(false);
    }
  });
}
