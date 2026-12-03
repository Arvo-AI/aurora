import test from 'node:test';
import assert from 'node:assert/strict';
import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { chmod, cp, lstat, mkdir, mkdtemp, readFile, readlink, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// The script people run with `curl -fsSL .../install.sh | sh` is served by the
// frontend (client/public/install.sh). It is run here with no network: the CLI
// it installs is this folder, packed, and Node is the one running the tests.
const CLI = fileURLToPath(new URL('..', import.meta.url));
const SCRIPT = fileURLToPath(new URL('../../client/public/install.sh', import.meta.url));
const VERSION = JSON.parse(await readFile(path.join(CLI, 'package.json'), 'utf8')).version;

const musl = process.platform === 'linux' && !process.report.getReport().header.glibcVersionRuntime;
const skip = process.platform === 'win32'
  ? 'the script is for macOS and Linux'
  : !existsSync(SCRIPT) ? 'client/public/install.sh is not in this tree' : false;

function sh(args, env, cwd = os.tmpdir()) {
  return new Promise((resolve) => {
    execFile(args[0], args.slice(1), { env, cwd, timeout: 60000 }, (error, stdout, stderr) => {
      resolve({ code: error ? (typeof error.code === 'number' ? error.code : 1) : 0, stdout, stderr });
    });
  });
}

const sha256 = async (file) => createHash('sha256').update(await readFile(file)).digest('hex');

async function tarball(root, name, fill) {
  const stage = path.join(root, `${name}-stage`);
  await fill(stage);
  const file = path.join(root, `${name}.tgz`);
  const made = await sh(['tar', '-czf', file, '-C', stage, '.'], { PATH: '/usr/bin:/bin' });
  assert.equal(made.code, 0, made.stderr);
  return file;
}

// What `npm pack` makes: the package's files under package/.
const packed = (root) => tarball(root, 'cli', async (stage) => {
  await mkdir(path.join(stage, 'package'), { recursive: true });
  for (const part of ['bin', 'src', 'plugin', 'package.json', 'README.md']) {
    await cp(path.join(CLI, part), path.join(stage, 'package', part), { recursive: true });
  }
});

async function machine(t, { onPath = true } = {}) {
  const root = await mkdtemp(path.join(os.tmpdir(), 'aurora-install-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const home = path.join(root, 'home');
  const bin = path.join(home, '.local', 'bin');
  await mkdir(bin, { recursive: true });
  const node = path.dirname(process.execPath);
  const env = {
    HOME: home,
    PATH: [...(onPath ? [bin] : []), node, '/usr/bin', '/bin'].join(':'),
    AURORA_CLI_TARBALL: await packed(root),
  };
  return { root, home, bin, env, dir: path.join(home, '.aurora-cli') };
}

// The script with one of its fixed lines changed, as a release would change it.
async function edited(root, from, to) {
  const text = await readFile(SCRIPT, 'utf8');
  assert.equal(text.split(from).length, 2, `the script has no single line ${from}`);
  const file = path.join(root, 'install-edited.sh');
  await writeFile(file, text.replace(from, to));
  return file;
}

test('the script installs the version of this package', { skip }, async () => {
  const text = await readFile(SCRIPT, 'utf8');
  assert.equal(/^CLI_VERSION="([^"]+)"$/m.exec(text)?.[1], VERSION);
});

test('with Node on the machine it installs, links itself on PATH and runs', { skip }, async (t) => {
  const m = await machine(t);
  const run = await sh(['/bin/sh', SCRIPT], m.env);
  assert.equal(run.code, 0, run.stderr);
  assert.match(run.stdout, new RegExp(`Aurora CLI ${VERSION.replaceAll('.', '\\.')} is installed`));
  assert.match(run.stdout, /Next: aurora setup/);

  assert.equal(await readlink(path.join(m.bin, 'aurora')), path.join(m.dir, 'bin', 'aurora'));
  const version = await sh(['aurora', '--version'], m.env);
  assert.equal(version.stdout.trim(), VERSION);
  // The machine's own Node is used: none is downloaded.
  assert.equal(existsSync(path.join(m.dir, 'node')), false);
  // Nothing else was written in the home folder.
  assert.equal(existsSync(path.join(m.home, '.aurora')), false);
});

test('running it again is safe', { skip }, async (t) => {
  const m = await machine(t);
  assert.equal((await sh(['/bin/sh', SCRIPT], m.env)).code, 0);
  const again = await sh(['/bin/sh', SCRIPT], m.env);
  assert.equal(again.code, 0, again.stderr);
  assert.match(again.stdout, /on PATH: .*\.local\/bin\/aurora/);
  assert.equal((await sh(['aurora', '--version'], m.env)).stdout.trim(), VERSION);
});

test('an aurora it did not put there is left alone', { skip }, async (t) => {
  const m = await machine(t);
  const theirs = path.join(m.bin, 'aurora');
  await writeFile(theirs, 'mine\n');
  const run = await sh(['/bin/sh', SCRIPT], m.env);
  assert.equal(run.code, 0, run.stderr);
  assert.equal(await readFile(theirs, 'utf8'), 'mine\n');
  assert.match(run.stdout, /Another aurora is at .* and was left as it is/);
  assert.equal((await sh([path.join(m.dir, 'bin', 'aurora'), '--version'], m.env)).stdout.trim(), VERSION);
});

test('with no folder on PATH to write to, it says how to run it', { skip }, async (t) => {
  const m = await machine(t, { onPath: false });
  const run = await sh(['/bin/sh', SCRIPT], m.env);
  assert.equal(run.code, 0, run.stderr);
  assert.match(run.stdout, /on PATH: no\./);
  assert.match(run.stdout, /export PATH=".*\.aurora-cli\/bin:\$PATH"/);
  assert.match(run.stdout, /Next: .*\.aurora-cli\/bin\/aurora setup/);
  // It did not make itself a place on PATH by editing a profile.
  for (const profile of ['.zshrc', '.bashrc', '.profile', '.bash_profile']) {
    assert.equal(existsSync(path.join(m.home, profile)), false, profile);
  }
});

test('an install from an earlier npm --prefix is replaced, not written through', { skip }, async (t) => {
  const m = await machine(t);
  const npmCopy = path.join(m.dir, 'lib', 'aurora.js');
  await mkdir(path.dirname(npmCopy), { recursive: true });
  await mkdir(path.join(m.dir, 'bin'), { recursive: true });
  await writeFile(npmCopy, 'the npm copy\n');
  await sh(['ln', '-s', npmCopy, path.join(m.dir, 'bin', 'aurora')], m.env);

  assert.equal((await sh(['/bin/sh', SCRIPT], m.env)).code, 0);
  assert.equal(await readFile(npmCopy, 'utf8'), 'the npm copy\n');
  assert.equal((await lstat(path.join(m.dir, 'bin', 'aurora'))).isSymbolicLink(), false);
});

test('a CLI download with the wrong hash is refused and nothing is installed', { skip }, async (t) => {
  const m = await machine(t);
  const wrong = await edited(m.root, 'CLI_SHA256=""', `CLI_SHA256="${'0'.repeat(64)}"`);
  const run = await sh(['/bin/sh', wrong], m.env);
  assert.notEqual(run.code, 0);
  assert.match(run.stderr, /the Aurora CLI download is not the file that was expected/);
  assert.equal(existsSync(path.join(m.dir, 'package')), false);
  assert.equal(existsSync(path.join(m.bin, 'aurora')), false);

  const right = await edited(m.root, 'CLI_SHA256=""', `CLI_SHA256="${await sha256(m.env.AURORA_CLI_TARBALL)}"`);
  assert.equal((await sh(['/bin/sh', right], m.env)).code, 0);
});

test('a file that is not the CLI is refused', { skip }, async (t) => {
  const m = await machine(t);
  const other = await tarball(m.root, 'other', async (stage) => {
    await mkdir(path.join(stage, 'package'), { recursive: true });
    await writeFile(path.join(stage, 'package', 'index.js'), '');
  });
  const run = await sh(['/bin/sh', SCRIPT], { ...m.env, AURORA_CLI_TARBALL: other });
  assert.notEqual(run.code, 0);
  assert.match(run.stderr, /that file is not the Aurora CLI/);
  assert.equal(existsSync(path.join(m.dir, 'bin', 'aurora')), false);
});

test('a source that is neither https nor a file on this machine is refused', { skip }, async (t) => {
  const m = await machine(t);
  for (const source of ['http://example.invalid/aurora-sre.tgz', 'aurora-sre.tgz', path.join(m.root, 'missing.tgz')]) {
    const run = await sh(['/bin/sh', SCRIPT], { ...m.env, AURORA_CLI_TARBALL: source });
    assert.notEqual(run.code, 0, source);
    assert.match(run.stderr, /^aurora install: /, source);
    assert.equal(existsSync(path.join(m.dir, 'package')), false, source);
  }
});

// A stand-in for the official Node build: the same layout, and a `node` that
// hands over to the Node running these tests.
const platform = `${process.platform}-${process.arch === 'x64' ? 'x64' : 'arm64'}`;

async function nodeBuild(root) {
  const text = await readFile(SCRIPT, 'utf8');
  const version = /^NODE_VERSION="([^"]+)"$/m.exec(text)[1];
  const name = `node-v${version}-${platform}`;
  return tarball(root, 'node', async (stage) => {
    await mkdir(path.join(stage, name, 'bin'), { recursive: true });
    await writeFile(path.join(stage, name, 'LICENSE'), 'license\n');
    await writeFile(path.join(stage, name, 'bin', 'node'), `#!/bin/sh\nexec '${process.execPath}' "$@"\n`);
    await chmod(path.join(stage, name, 'bin', 'node'), 0o755);
  }).then(async (file) => {
    // Members are named ./node-v…; the script asks for them by their plain name.
    const plain = path.join(root, 'node-plain.tgz');
    const made = await sh(['tar', '-czf', plain, '-C', path.join(root, 'node-stage'), name], { PATH: '/usr/bin:/bin' });
    assert.equal(made.code, 0, made.stderr);
    await rm(file);
    return plain;
  });
}

// A machine whose only Node is too old to run the CLI.
async function oldNode(m) {
  const stubs = path.join(m.root, 'stubs');
  await mkdir(stubs, { recursive: true });
  await writeFile(path.join(stubs, 'node'), '#!/bin/sh\nprintf 16\n');
  await chmod(path.join(stubs, 'node'), 0o755);
  return { ...m.env, PATH: [m.bin, stubs, '/usr/bin', '/bin'].join(':') };
}

const hashLine = () => `NODE_SHA256_${platform.replace('-', '_')}=`;

test('with no usable Node it installs its own copy, and the CLI runs on it', { skip: skip || (musl && 'no official Node build for musl') }, async (t) => {
  const m = await machine(t);
  const build = await nodeBuild(m.root);
  const text = await readFile(SCRIPT, 'utf8');
  const pinned = new RegExp(`^${hashLine()}"([0-9a-f]{64})"$`, 'm').exec(text)?.[1];
  assert.ok(pinned, `the script pins a hash for ${platform}`);
  const script = await edited(m.root, `${hashLine()}"${pinned}"`, `${hashLine()}"${await sha256(build)}"`);

  const env = { ...(await oldNode(m)), AURORA_NODE_TARBALL: build };
  const run = await sh(['/bin/sh', script], env);
  assert.equal(run.code, 0, run.stderr);
  assert.match(run.stdout, /No Node 18 or later on this machine/);
  assert.match(run.stdout, /Node: +its own copy/);
  assert.equal(existsSync(path.join(m.dir, 'node', 'bin', 'node')), true);
  // `aurora` runs on that copy although the Node on PATH cannot run it.
  assert.equal((await sh(['aurora', '--version'], env)).stdout.trim(), VERSION);

  // Once the machine has a Node that will do, the copy is dropped.
  assert.equal((await sh(['/bin/sh', script], m.env)).code, 0);
  assert.equal(existsSync(path.join(m.dir, 'node')), false);
});

test('a Node build that is not the pinned one is refused, wherever it came from', { skip: skip || (musl && 'no official Node build for musl') }, async (t) => {
  const m = await machine(t);
  const run = await sh(['/bin/sh', SCRIPT], { ...m.env, AURORA_OWN_NODE: '1', AURORA_NODE_TARBALL: await nodeBuild(m.root) });
  assert.notEqual(run.code, 0);
  assert.match(run.stderr, /the Node download is not the file that was expected/);
  assert.equal(existsSync(path.join(m.dir, 'node')), false);
  assert.equal(existsSync(path.join(m.dir, 'package')), false);
});

test('on a system it has no Node build for, it says to install Node', { skip }, async (t) => {
  const m = await machine(t);
  const env = await oldNode(m);
  await writeFile(path.join(m.root, 'stubs', 'uname'), '#!/bin/sh\necho SunOS\n');
  await chmod(path.join(m.root, 'stubs', 'uname'), 0o755);
  const run = await sh(['/bin/sh', SCRIPT], env);
  assert.notEqual(run.code, 0);
  assert.match(run.stderr, /no Node build is known for SunOS\. Install Node and run this again/);
});
