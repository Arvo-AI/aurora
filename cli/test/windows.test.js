// Windows. Most of these run on every machine, by telling the code it is on
// Windows and giving it real files to look at. The ones marked `on Windows`
// run only there (the windows job in .github/workflows/linters.yml), because
// what they check is the operating system itself.

import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { connect } from '../src/agents.js';
import { CLI_VERSION, readConfig, writeConfig } from '../src/config.js';
import { detect } from '../src/detect.js';
import { launcherScript, run, which } from '../src/exec.js';
import { decorate, describe } from '../src/inventory.js';
import { ancestors, parentGone } from '../src/parent.js';
import { ENTRY, monitorCommand } from '../src/plugin.js';
import { handle } from '../src/runner.js';
import { agentPid } from '../src/watch.js';

const onWindows = process.platform === 'win32';

async function folderWith(...names) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'aurora-win-'));
  for (const name of names) await writeFile(path.join(dir, name), '');
  return dir;
}

test('a program is found by its Windows extension, and only a real executable is', async () => {
  const empty = await folderWith();
  const dir = await folderWith('aws.exe', 'az.cmd', 'gcloud.cmd', 'gcloud.ps1', 'kubectl', 'tool.com');
  const env = { PATH: `${empty};${dir}` };
  try {
    assert.equal(await which('aws', env, 'win32'), path.join(dir, 'aws.exe'));
    assert.equal(await which('tool', env, 'win32'), path.join(dir, 'tool.com'));
    // A script is never what gets started.
    assert.equal(await which('az', env, 'win32'), null);
    assert.equal(await which('gcloud', env, 'win32'), null);
    // A file with no extension is not a Windows program.
    assert.equal(await which('kubectl', env, 'win32'), null);
    // The script is found so the refusal can name it.
    assert.equal(await launcherScript('az', env, 'win32'), path.join(dir, 'az.cmd'));
    assert.equal(await launcherScript('gcloud', env, 'win32'), path.join(dir, 'gcloud.cmd'));
    assert.equal(await launcherScript('aws', env, 'win32'), null);
    // Windows often spells the variable Path.
    assert.equal(await which('aws', { Path: dir }, 'win32'), path.join(dir, 'aws.exe'));
    // Nothing that is not a plain program name is looked for.
    assert.equal(await which('..\\aws', env, 'win32'), null);
    assert.equal(await launcherScript('a b', env, 'win32'), null);
  } finally {
    await rm(dir, { recursive: true, force: true });
    await rm(empty, { recursive: true, force: true });
  }
});

test('off Windows nothing changes: no extension is tried and there are no launcher scripts', async () => {
  const dir = await folderWith('aws.exe', 'az.cmd');
  try {
    for (const platform of ['darwin', 'linux']) {
      assert.equal(await which('aws', { PATH: dir }, platform), null);
      assert.equal(await launcherScript('az', { PATH: dir }, platform), null);
    }
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('a command for a tool that is only a script is refused, and the refusal says why', async () => {
  const dir = await folderWith('az.cmd');
  const env = { PATH: dir };
  const audited = [];
  const ran = [];
  try {
    const result = await handle({ id: 'c1', argv: ['az', 'group', 'list'] }, {
      config: { scope: { az: { subscriptions: [{ name: 'Prod', id: '11111111-2222-3333-4444-555555555555' }] }, without: [] } },
      env,
      deps: {
        which: (program, e) => which(program, e, 'win32'),
        launcherScript: (program, e) => launcherScript(program, e, 'win32'),
        run: async (...args) => { ran.push(args); return { exit_code: 0, stdout: '', stderr: '' }; },
        audit: async (entry) => { audited.push(entry); },
      },
    });
    assert.equal(result.exit_code, null);
    assert.match(result.refused, /az starts through a script on Windows \(az\.cmd\)/);
    assert.match(result.refused, /never runs a command through a shell/);
    assert.deepEqual(ran, []);
    assert.equal(audited.length, 1);
    assert.equal(audited[0].decision, 'refused');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('a tool that is only a script is listed as found and not run', () => {
  const inventory = {
    tools: [
      { id: 'aws', label: 'AWS CLI', path: 'C:\\Program Files\\Amazon\\AWSCLIV2\\aws.EXE', accounts: [{ name: 'work', active: true }] },
      { id: 'az', label: 'Azure CLI', path: 'C:\\Program Files\\Microsoft SDKs\\Azure\\CLI2\\wbin\\az.CMD',
        accounts: [{ name: 'Prod', id: '11111111-2222-3333-4444-555555555555', active: true }] },
    ],
  };
  const scope = {
    aws: { profiles: ['work'] },
    az: { subscriptions: [{ name: 'Prod', id: '11111111-2222-3333-4444-555555555555' }] },
    without: [],
  };
  const decorated = decorate(inventory, scope);
  const [aws, az] = decorated.tools;
  assert.equal(aws.runnable, true);
  assert.equal(aws.through_script, undefined);
  assert.equal(az.runnable, false);
  assert.equal(az.through_script, 'az.CMD');
  const said = describe(decorated, scope);
  assert.deepEqual(said.runs, ['aws: profile work']);
  assert.deepEqual(said.idle, ['az: found, but on Windows it starts through a script (az.CMD), which Aurora does not run']);
});

test('on Windows this process stops when the one that started it is gone', () => {
  // The parent id never changes on Windows, so the parent itself is asked for.
  assert.equal(parentGone({ platform: 'win32', ppid: 4242, startedBy: 4242, isAlive: () => true }), false);
  assert.equal(parentGone({ platform: 'win32', ppid: 4242, startedBy: 4242, isAlive: () => false }), true);
  // Elsewhere an orphan is handed to process 1, as before.
  for (const platform of ['darwin', 'linux']) {
    assert.equal(parentGone({ platform, ppid: 1, startedBy: 4242, isAlive: () => true }), true);
    assert.equal(parentGone({ platform, ppid: 4242, startedBy: 4242, isAlive: () => false }), false);
  }
});

// The real process table of whatever machine this runs on, Windows included.
test('the processes above a process are found, nearest first', async () => {
  const child = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
  try {
    const chain = await ancestors({ start: child.pid });
    assert.deepEqual(chain.slice(0, 2).map((entry) => entry.pid), [child.pid, process.pid]);
    assert.match(chain[0].name, /node/i);
  } finally {
    child.kill();
  }
});

test('on Windows the agent is not looked for with ps', async () => {
  assert.equal(await agentPid(process.ppid, 'win32'), null);
});

test('an agent that is only a script is not run to connect it: setup says to add the entry', async () => {
  const home = await mkdtemp(path.join(os.tmpdir(), 'aurora-win-home-'));
  const dir = await folderWith('codex.cmd');
  const ran = [];
  try {
    const rows = await connect({
      env: { PATH: dir },
      home,
      server: ['C:\\Program Files\\nodejs\\node.exe', 'C:\\aurora\\bin\\aurora.js', 'mcp'],
      deps: {
        which: (program, env) => which(program, env, 'win32'),
        launcherScript: (program, env) => launcherScript(program, env, 'win32'),
        run: async (...args) => { ran.push(args); return { ok: true, detail: '' }; },
      },
    });
    assert.deepEqual(ran, []);
    assert.equal(rows.length, 1);
    assert.equal(rows[0].id, 'codex');
    assert.equal(rows[0].ok, false);
    assert.match(rows[0].detail, /codex starts through a script \(codex\.cmd\)/);
    assert.match(rows[0].detail, /aurora mcp-config/);
  } finally {
    await rm(home, { recursive: true, force: true });
    await rm(dir, { recursive: true, force: true });
  }
});

test('an agent kept in a config file is connected whether its program is a script or not', async () => {
  const home = await mkdtemp(path.join(os.tmpdir(), 'aurora-win-home-'));
  const dir = await folderWith('opencode.cmd');
  try {
    await mkdir(path.join(home, '.cursor'), { recursive: true });
    const rows = await connect({
      env: { PATH: dir },
      home,
      server: ['node.exe', 'aurora.js', 'mcp'],
      deps: {
        which: (program, env) => which(program, env, 'win32'),
        launcherScript: (program, env) => launcherScript(program, env, 'win32'),
        run: async () => ({ ok: true, detail: '' }),
      },
    });
    assert.deepEqual(rows.map((row) => [row.id, row.ok]), [['cursor', true], ['opencode', true]]);
  } finally {
    await rm(home, { recursive: true, force: true });
    await rm(dir, { recursive: true, force: true });
  }
});

// ---- on a real Windows machine only ----

test('on Windows: a real program is found and run with no shell', { skip: !onWindows }, async () => {
  const file = await which('cmd');
  assert.match(file, /cmd\.exe$/i);
  const result = await run(file, ['/d', '/c', 'echo', 'hello'], { env: process.env, cwd: os.tmpdir(), timeoutMs: 20000 });
  assert.equal(result.exit_code, 0);
  assert.match(result.stdout, /hello/);
});

test('on Windows: npm is a script, so it is found as one and never as a program', { skip: !onWindows }, async () => {
  assert.equal(await which('npm'), null);
  assert.match(await launcherScript('npm'), /npm\.(cmd|bat|ps1)$/i);
});

test('on Windows: a program that runs too long is stopped', { skip: !onWindows }, async () => {
  const file = await which('ping');
  const result = await run(file, ['-n', '30', '127.0.0.1'], { env: process.env, cwd: os.tmpdir(), timeoutMs: 1500 });
  assert.equal(result.timed_out, true);
  assert.ok(result.duration_ms < 15000);
});

test('on Windows: the parent is seen while it is there and missed once it is gone', { skip: !onWindows }, async () => {
  assert.equal(parentGone(), false);
  const child = spawn(await which('cmd'), ['/d', '/c', 'exit'], { stdio: 'ignore', windowsHide: true });
  await new Promise((resolve) => child.on('close', resolve));
  assert.equal(parentGone({ startedBy: child.pid }), true);
});

test('on Windows: the config file is written, read back and written over', { skip: !onWindows }, async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'aurora-win-cfg-'));
  const env = { ...process.env, AURORA_HOME: dir };
  try {
    await writeConfig({ url: 'https://example.test', token: 'laptop_first_token_0001', scope: { without: [] } }, env);
    assert.equal((await readConfig(env)).token, 'laptop_first_token_0001');
    await writeConfig({ url: 'https://example.test', token: 'laptop_second_token_0002', scope: { without: [] } }, env);
    assert.equal((await readConfig(env)).token, 'laptop_second_token_0002');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('on Windows: looking for tools finishes, scripts and all', { skip: !onWindows }, async () => {
  const inventory = await detect({ env: { ...process.env, AURORA_NO_SHELL_ENV: '1' } });
  assert.equal(inventory.host.platform, 'win32');
  assert.ok(Array.isArray(inventory.tools));
  // Whatever was found as a script is never marked as something Aurora runs.
  for (const tool of decorate(inventory, { without: [] }).tools) {
    if (/\.(cmd|bat|ps1)$/i.test(String(tool.path || ''))) assert.equal(tool.runnable, false, tool.id);
  }
});

test('the monitor command starts with a bare word and uses forward slashes on Windows', () => {
  const entry = 'C:\\Users\\Jo Smith\\AppData\\Roaming\\npm\\node_modules\\aurora-sre\\bin\\aurora.js';
  const slashed = '"C:/Users/Jo Smith/AppData/Roaming/npm/node_modules/aurora-sre/bin/aurora.js"';
  assert.equal(monitorCommand('D:\\app\\node.exe', entry, 'watch', 'win32'), `D:/app/node.exe ${slashed} watch`);
  // A path that needs quotes cannot come first: PowerShell reads a quoted first word as a value, not a program.
  assert.equal(monitorCommand('C:\\Program Files\\nodejs\\node.exe', entry, 'watch', 'win32'), `node ${slashed} watch`);
  // A `$` in the path stays a `$`: single quotes are read as they are by PowerShell and by Git Bash.
  assert.equal(monitorCommand('D:\\app\\node.exe', 'C:\\Users\\svc$build\\aurora.js', 'watch', 'win32'), "D:/app/node.exe 'C:/Users/svc$build/aurora.js' watch");
  // Elsewhere nothing changes.
  assert.equal(monitorCommand('/usr/local/bin/node', '/opt/a b/aurora.js', 'watch', 'darwin'), '"/usr/local/bin/node" "/opt/a b/aurora.js" watch');
});

test('on Windows: PowerShell, cmd and Git Bash each run the monitor command', { skip: !onWindows }, async () => {
  const command = monitorCommand(process.execPath, ENTRY, '--version');
  const printed = (file, args, options = {}) => new Promise((resolve) => {
    const child = spawn(file, args, { ...options, stdio: ['ignore', 'pipe', 'ignore'] });
    let text = '';
    child.stdout.on('data', (chunk) => { text += chunk; });
    child.on('error', () => resolve(null));
    child.on('close', () => resolve(text.trim()));
  });
  // Encoded, so that what PowerShell reads is the command itself and not this test's quoting of it.
  const encoded = Buffer.from(command, 'utf16le').toString('base64');
  assert.equal(await printed('powershell.exe', ['-NoProfile', '-NonInteractive', '-EncodedCommand', encoded]), CLI_VERSION);
  assert.equal(await printed('cmd.exe', ['/d', '/s', '/c', `"${command}"`], { windowsVerbatimArguments: true }), CLI_VERSION);
  const bash = await which('bash', { PATH: 'C:\\Program Files\\Git\\bin' }, 'win32');
  if (bash) assert.equal(await printed(bash, ['-c', command]), CLI_VERSION);
});
