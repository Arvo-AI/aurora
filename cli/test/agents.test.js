import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { HARNESSES, connect, disconnect, manualEntry, serverCommand } from '../src/agents.js';
import { setupEnv, withSetupEnv } from '../src/engine.js';
import { desktop, notification } from '../src/notify.js';

const SERVER = ['/usr/bin/node', '/opt/aurora/bin/aurora.js', 'mcp'];

async function withHome(work) {
  const home = await mkdtemp(path.join(os.tmpdir(), 'aurora-agents-'));
  try {
    return await work(home);
  } finally {
    await rm(home, { recursive: true, force: true });
  }
}

// A machine with the named programs on its PATH, recording what was run.
function machine(installed, { failing = [] } = {}) {
  const ran = [];
  return {
    ran,
    deps: {
      which: async (bin) => (installed.includes(bin) ? `/bin/${bin}` : null),
      run: async (file, args) => {
        ran.push([path.basename(file), ...args]);
        const adding = args[1] === 'add';
        return { ok: !(adding && failing.includes(path.basename(file))), detail: adding ? 'it said no' : '' };
      },
    },
  };
}

test('the entry a harness is given is this exact node and this exact file', () => {
  const [node, entry, word] = serverCommand();
  assert.equal(node, process.execPath);
  assert.match(entry, /bin[\\/]aurora\.js$/);
  assert.equal(word, 'mcp');
  assert.deepEqual(manualEntry({ node: 'n', entry: 'e' }), { mcpServers: { 'aurora-laptop': { command: 'n', args: ['e', 'mcp'] } } });
});

test('a machine with no coding agents connects nothing and runs nothing', async () => {
  await withHome(async (home) => {
    const { ran, deps } = machine([]);
    assert.deepEqual(await connect({ home, server: SERVER, deps }), []);
    assert.deepEqual(ran, []);
  });
});

test('Codex is connected with its own command, after clearing an older entry', async () => {
  await withHome(async (home) => {
    const { ran, deps } = machine(['codex']);
    const rows = await connect({ home, server: SERVER, deps });
    assert.deepEqual(rows, [{ id: 'codex', label: 'Codex', ok: true, detail: '' }]);
    assert.deepEqual(ran, [
      ['codex', 'mcp', 'remove', 'aurora-laptop'],
      ['codex', 'mcp', 'add', 'aurora-laptop', '--', ...SERVER],
    ]);
  });
});

test('every command-line harness that is installed is connected, and one refusal stops nothing', async () => {
  await withHome(async (home) => {
    const { ran, deps } = machine(['codex', 'gemini', 'copilot', 'amp'], { failing: ['gemini'] });
    const rows = await connect({ home, server: SERVER, deps });
    assert.deepEqual(rows.map((r) => [r.id, r.ok]), [['codex', true], ['gemini', false], ['copilot', true], ['amp', true]]);
    assert.equal(rows[1].detail, 'it said no');
    assert.ok(ran.some((c) => c.join(' ') === `gemini mcp add -s user aurora-laptop ${SERVER.join(' ')}`));
  });
});

test('no harness is given a command that could write into a project', () => {
  // A scope flag, where the harness has one, must say "user".
  const gemini = HARNESSES.find((h) => h.id === 'gemini').add(SERVER);
  assert.deepEqual(gemini.slice(2, 4), ['-s', 'user']);
  assert.equal(HARNESSES.some((h) => h.id === 'devin'), false);
  // opencode is connected through its global config file, never its `mcp add`.
  assert.equal(typeof HARNESSES.find((h) => h.id === 'opencode').add, 'undefined');
});

test('Cursor gets one entry in its file and keeps the servers it already had', async () => {
  await withHome(async (home) => {
    const file = path.join(home, '.cursor', 'mcp.json');
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, JSON.stringify({ mcpServers: { other: { url: 'https://example.test/mcp' } }, theme: 'dark' }));
    const rows = await connect({ home, server: SERVER, deps: machine([]).deps });
    assert.deepEqual(rows, [{ id: 'cursor', label: 'Cursor', ok: true, detail: file }]);
    const written = JSON.parse(await readFile(file, 'utf8'));
    assert.deepEqual(written.mcpServers.other, { url: 'https://example.test/mcp' });
    assert.deepEqual(written.mcpServers['aurora-laptop'], { command: SERVER[0], args: SERVER.slice(1) });
    assert.equal(written.theme, 'dark');

    assert.deepEqual(await disconnect({ home, deps: machine([]).deps }), ['cursor']);
    const after = JSON.parse(await readFile(file, 'utf8'));
    assert.deepEqual(Object.keys(after.mcpServers), ['other']);
  });
});

test('an empty Cursor file is treated as no servers, and a broken one is left alone', async () => {
  await withHome(async (home) => {
    const file = path.join(home, '.cursor', 'mcp.json');
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, '');
    assert.equal((await connect({ home, server: SERVER, deps: machine([]).deps }))[0].ok, true);
    assert.ok(JSON.parse(await readFile(file, 'utf8')).mcpServers['aurora-laptop']);

    await writeFile(file, '{ this is not json');
    const rows = await connect({ home, server: SERVER, deps: machine([]).deps });
    assert.equal(rows[0].ok, false);
    assert.equal(await readFile(file, 'utf8'), '{ this is not json');
  });
});

test('a machine without Cursor gets no Cursor folder', async () => {
  await withHome(async (home) => {
    assert.deepEqual(await connect({ home, server: SERVER, deps: machine([]).deps }), []);
    await assert.rejects(readFile(path.join(home, '.cursor', 'mcp.json'), 'utf8'));
  });
});

test('disconnect takes Aurora out of the harnesses that are installed', async () => {
  await withHome(async (home) => {
    const { ran, deps } = machine(['codex', 'amp']);
    assert.deepEqual(await disconnect({ home, deps }), ['codex', 'amp']);
    assert.deepEqual(ran, [['codex', 'mcp', 'remove', 'aurora-laptop'], ['amp', 'mcp', 'remove', 'aurora-laptop']]);
  });
});

test('setup keeps where the tools are, and a harness with a bare environment still finds them', () => {
  const kept = setupEnv({ PATH: '/usr/local/bin:/usr/bin', KUBECONFIG: '/k/config', AWS_SECRET_ACCESS_KEY: 'never', HOME: '/h' });
  assert.deepEqual(kept, { PATH: '/usr/local/bin:/usr/bin', KUBECONFIG: '/k/config' });

  const bare = withSetupEnv({ PATH: '/usr/bin:/bin', HOME: '/h' }, { env: kept });
  assert.equal(bare.PATH, '/usr/bin:/bin:/usr/local/bin');
  assert.equal(bare.KUBECONFIG, '/k/config');
  // What the process already has wins.
  assert.equal(withSetupEnv({ PATH: '/x', KUBECONFIG: '/mine' }, { env: kept }).KUBECONFIG, '/mine');
  assert.deepEqual(withSetupEnv({ PATH: '/x' }, {}), { PATH: '/x' });
});

test('the desktop notification cannot be turned into a script by a report', async () => {
  const note = notification({
    title: 't', service: 'checkout', severity: 'high',
    summary: 'The root cause is "bad" \\ thing\nwith a newline" & do shell script "rm -rf ~"',
  });
  assert.equal(note.subtitle, 'checkout (high)');
  const calls = [];
  const run = (file, args, _options, done) => { calls.push([file, args]); done(null); };
  assert.equal(await desktop(note, { platform: 'darwin', run, env: {} }), true);
  const script = calls[0][1][1];
  assert.equal(calls[0][0], '/usr/bin/osascript');
  assert.equal(script.includes('\n'), false);
  // Every quote inside the three strings is escaped, so the script is still one statement.
  const unescaped = script.replace(/\\\\/g, '').replace(/\\"/g, '');
  assert.equal((unescaped.match(/"/g) || []).length, 6);

  assert.equal(await desktop(note, { platform: 'darwin', run, env: { AURORA_NO_NOTIFY: '1' } }), false);
  assert.equal(await desktop(note, { platform: 'win32', run, env: {} }), false);
  assert.equal(await desktop(note, { platform: 'linux', run: (f, a, o, done) => done(new Error('no notify-send')), env: {} }), false);
});

test('opencode gets its own shape in the global config it made for itself', async () => {
  await withHome(async (home) => {
    const folder = path.join(home, '.config', 'opencode');
    // Installed and never run: no config yet.
    const first = await connect({ home, server: SERVER, deps: machine(['opencode']).deps });
    const plain = path.join(folder, 'opencode.json');
    assert.deepEqual(first, [{ id: 'opencode', label: 'opencode', ok: true, detail: plain }]);
    assert.deepEqual(JSON.parse(await readFile(plain, 'utf8')), {
      $schema: 'https://opencode.ai/config.json',
      mcp: { 'aurora-laptop': { type: 'local', command: SERVER, enabled: true } },
    });
    await rm(plain);

    // After its first run opencode has an opencode.jsonc. That one is used, and what was in it is kept.
    const own = path.join(folder, 'opencode.jsonc');
    await writeFile(own, JSON.stringify({ $schema: 'https://opencode.ai/config.json', theme: 'x', mcp: { other: { type: 'remote', url: 'https://example.test' } } }));
    const second = await connect({ home, server: SERVER, deps: machine(['opencode']).deps });
    assert.equal(second[0].detail, own);
    const merged = JSON.parse(await readFile(own, 'utf8'));
    assert.equal(merged.theme, 'x');
    assert.deepEqual(Object.keys(merged.mcp).sort(), ['aurora-laptop', 'other']);
    assert.deepEqual(await disconnect({ home, deps: machine(['opencode']).deps }), ['opencode']);
    assert.deepEqual(Object.keys(JSON.parse(await readFile(own, 'utf8')).mcp), ['other']);
  });
});

test('an opencode config that holds comments is left exactly as it was', async () => {
  await withHome(async (home) => {
    const own = path.join(home, '.config', 'opencode', 'opencode.jsonc');
    await mkdir(path.dirname(own), { recursive: true });
    const text = '{\n  // my models\n  "theme": "x",\n}\n';
    await writeFile(own, text);
    const rows = await connect({ home, server: SERVER, deps: machine(['opencode']).deps });
    assert.equal(rows[0].ok, false);
    assert.match(rows[0].detail, /not plain JSON/);
    assert.equal(await readFile(own, 'utf8'), text);
  });
});
