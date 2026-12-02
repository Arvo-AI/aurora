// Which of your logins Aurora may read through.
//
// A laptop is often signed in to more than the company's production: a
// client's account, a personal one, another cluster. Setup records the
// profiles, clusters and GitHub owners that are in scope, and a command that
// names anything else is refused here, before it starts. A command that names
// nothing gets the first one in scope, never whatever happens to be current.
//
// A login is named once. aws, kubectl and gh all use the last of a repeated
// flag, so a command that names one twice is refused instead of read.
//
// This is also where a program's environment is chosen. The coding agent that
// started Aurora hands it everything the engineer has exported: cloud keys,
// tokens, API keys for other tools. A program gets what it needs to find
// itself, its own configuration and the network, and nothing else.

import { AZ_PIN, azCommand, gcloudCommand } from './cloudrules.js';
import { flagValues, ghWords } from './readonly.js';

const no = (reason) => ({ allowed: false, reason });
const short = (text, n = 60) => String(text).slice(0, n);

const COMMON_ENV = new Set([
  'PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'LANG', 'TZ', 'TMPDIR', 'TEMP', 'TMP', 'TERM',
  'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY',
  'http_proxy', 'https_proxy', 'no_proxy', 'all_proxy',
  'SSL_CERT_FILE', 'SSL_CERT_DIR',
  'XDG_CONFIG_HOME', 'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME',
  'SystemRoot', 'SYSTEMROOT', 'WINDIR', 'ComSpec', 'PATHEXT',
  'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'APPDATA', 'LOCALAPPDATA',
]);

// The variables of `env` a program may see: the common ones, the ones named,
// and the ones that start with one of `prefixes`.
export function environmentFor(env, names = [], prefixes = []) {
  const out = {};
  for (const [name, value] of Object.entries(env || {})) {
    if (value === undefined) continue;
    if (COMMON_ENV.has(name) || name.startsWith('LC_') || names.includes(name)
        || prefixes.some((prefix) => name.startsWith(prefix))) {
      out[name] = value;
    }
  }
  return out;
}

// ---------------------------------------------------------------- aws

// Exported keys win over AWS_PROFILE, so with a profile in scope they are not
// passed on at all.
const AWS_CREDENTIAL_ENV = /^AWS_(ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN|SECURITY_TOKEN|PROFILE|DEFAULT_PROFILE|ROLE_ARN|ROLE_SESSION_NAME|WEB_IDENTITY_TOKEN_FILE|CONTAINER_.*|CREDENTIAL_.*)$/;
const AWS_REDIRECTING_ENV = /^AWS_(ENDPOINT_URL.*|IGNORE_CONFIGURED_ENDPOINT_URLS|CA_BUNDLE)$/;

function awsScope(argv, scope, env) {
  const profiles = scope?.profiles || [];
  const named = flagValues(argv.slice(1), ['--profile']);
  if (named.length > 1) return no('name --profile once');
  const fromEnvironment = !profiles.length && Boolean(scope?.environment);
  const nextEnv = environmentFor(env, [], ['AWS_']);
  for (const name of Object.keys(nextEnv)) {
    if (AWS_REDIRECTING_ENV.test(name) || (!fromEnvironment && AWS_CREDENTIAL_ENV.test(name))) {
      delete nextEnv[name];
    }
  }
  nextEnv.AWS_PAGER = '';
  nextEnv.AWS_CLI_AUTO_PROMPT = 'off';
  if (named.length) {
    if (!profiles.includes(named[0])) {
      return no(`the AWS profile '${short(named[0])}' is not in scope (in scope: ${profiles.join(', ') || 'none'})`);
    }
    nextEnv.AWS_PROFILE = named[0];
    return { allowed: true, argv, env: nextEnv };
  }
  if (!profiles.length) {
    return fromEnvironment ? { allowed: true, argv, env: nextEnv } : no('no AWS profile is in scope');
  }
  // In the command itself, not only in the environment: nothing the aws CLI
  // reads from anywhere else outranks --profile.
  nextEnv.AWS_PROFILE = profiles[0];
  return { allowed: true, argv: [argv[0], '--profile', profiles[0], ...argv.slice(1)], env: nextEnv };
}

// ---------------------------------------------------------------- kubectl

// kubectl signs in through whatever the kubeconfig names (aws, gcloud, az,
// tsh, doctl, oci), so the variables those read are passed on.
const KUBECTL_ENV = ['KUBECONFIG', 'KUBECACHEDIR', 'USE_GKE_GCLOUD_AUTH_PLUGIN', 'BOTO_CONFIG'];
const KUBECTL_ENV_PREFIXES = ['AWS_', 'CLOUDSDK_', 'GOOGLE_', 'AZURE_', 'ARM_', 'TELEPORT_', 'DIGITALOCEAN_', 'OCI_'];

function kubectlScope(argv, scope, env) {
  const contexts = scope?.contexts || [];
  if (!contexts.length) return no('no Kubernetes context is in scope');
  const named = flagValues(argv.slice(1), ['--context']);
  if (named.length > 1) return no('name --context once');
  const nextEnv = environmentFor(env, KUBECTL_ENV, KUBECTL_ENV_PREFIXES);
  if (named.length) {
    return contexts.includes(named[0])
      ? { allowed: true, argv, env: nextEnv }
      : no(`the Kubernetes context '${short(named[0])}' is not in scope (in scope: ${contexts.join(', ')})`);
  }
  return { allowed: true, argv: [argv[0], '--context', contexts[0], ...argv.slice(1)], env: nextEnv };
}

// ---------------------------------------------------------------- gh

// OWNER/REPO or HOST/OWNER/REPO. gh also takes a URL here, and reads the host
// from it; that form is refused.
const GH_REPO = /^(?:([a-z0-9.-]+)\/)?([a-z0-9][a-z0-9-]*)\/([a-z0-9._-]+)$/i;
const GH_OWNER = /^[a-z0-9][a-z0-9-]*$/i;
// `repo:other/x`, `org:other`, `user:other` inside a search widen it to that owner.
const NAMES_AN_OWNER = /(^|[\s(])-?(repo|org|user|owner)\s*:/i;

const repoTarget = (value) => {
  const match = GH_REPO.exec(value);
  return match
    ? { owner: match[2].toLowerCase(), host: match[1] ? match[1].toLowerCase() : null }
    : { problem: 'write the repository as OWNER/REPO' };
};

// The owner (org or user) and host a gh command reads from. Each is null when
// the command names none.
function ghTarget(args, words) {
  const repos = flagValues(args, ['--repo', '-R']);
  if (repos.length > 1) return { problem: 'name --repo once' };
  if (repos.length) return repoTarget(repos[0]);
  const owners = flagValues(args, ['--owner']);
  if (owners.length > 1) return { problem: 'name --owner once' };
  if (owners.length) {
    return GH_OWNER.test(owners[0])
      ? { owner: owners[0].toLowerCase(), host: null } : { problem: 'write --owner as a single name' };
  }
  if (words[0] === 'repo' && words[2]) {
    if (words[2].includes('/')) return repoTarget(words[2]);
    return GH_OWNER.test(words[2])
      ? { owner: words[2].toLowerCase(), host: null } : { problem: 'write the owner as a single name' };
  }
  if (words[0] === 'api' && words[1]) {
    const match = words[1].replace(/^\/+/, '').match(/^(repos|orgs|users)\/([^/?]+)/i);
    return { owner: match ? match[2].toLowerCase() : null, host: null };
  }
  return { owner: null, host: null };
}

function ghScope(argv, scope, env) {
  const hosts = (scope?.hosts || []).map((h) => h.toLowerCase());
  if (!hosts.length) return no('no GitHub login is in scope');
  const args = argv.slice(1);
  const hostnames = flagValues(args, ['--hostname']);
  if (hostnames.length > 1) return no('name --hostname once');
  const hostname = hostnames.length ? hostnames[0].toLowerCase() : null;
  if (hostname !== null && !hosts.includes(hostname)) {
    return no(`the GitHub host '${short(hostname)}' is not in scope`);
  }
  const { words } = ghWords(args);
  const target = ghTarget(args, words);
  if (target.problem) return no(target.problem);
  if (target.host !== null && !hosts.includes(target.host)) {
    return no(`the GitHub host '${short(target.host)}' is not in scope`);
  }
  // A token is only ever sent to a host in scope: gh is told which host it is
  // talking to, and the token for other servers is passed on only when one of
  // those servers is in scope.
  const tokens = hosts.every((h) => h === 'github.com')
    ? ['GH_TOKEN', 'GITHUB_TOKEN']
    : ['GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN'];
  const nextEnv = {
    ...environmentFor(env, ['GH_CONFIG_DIR', ...tokens]),
    GH_HOST: hostname || target.host || hosts[0],
    GH_PROMPT_DISABLED: '1',
    GH_NO_UPDATE_NOTIFIER: '1',
    GH_PAGER: '',
    NO_COLOR: '1',
  };
  if (words[0] === 'auth') return { allowed: true, argv, env: nextEnv };
  if (scope.all_owners) return { allowed: true, argv, env: nextEnv };
  const owners = (scope.owners || []).map((o) => o.toLowerCase());
  const searchText = [
    ...(words[0] === 'search' ? words.slice(2) : []),
    ...flagValues(args, ['--search', '-S']),
  ];
  if (searchText.some((text) => NAMES_AN_OWNER.test(text))) {
    return no('name the owner with --owner or --repo, not inside the search text');
  }
  if (target.owner === null) {
    return no(`name the repository with --repo OWNER/REPO (in scope: ${owners.join(', ') || 'none'})`);
  }
  if (!owners.includes(target.owner)) {
    return no(`the GitHub owner '${short(target.owner)}' is not in scope (in scope: ${owners.join(', ') || 'none'})`);
  }
  return { allowed: true, argv, env: nextEnv };
}

// ---------------------------------------------------------------- gcloud

// gcloud gets where its own configuration lives and nothing else: a token, an
// endpoint or another account exported in the environment is not passed on.
const GCLOUD_ENV = ['CLOUDSDK_CONFIG', 'CLOUDSDK_PYTHON'];
const PROJECT_REF = /projects\/([^/\s"',)]+)/g;

function gcloudScope(argv, scope, env) {
  const projects = scope?.projects || [];
  if (!scope?.account || !projects.length) return no('no Google Cloud project is in scope');
  const command = gcloudCommand(argv.slice(1));
  if (command.problem) return no(command.problem);
  const outside = (id) => no(`the Google Cloud project '${short(id)}' is not in scope (in scope: ${projects.join(', ')})`);
  const named = command.flags.find(([name]) => name === '--project');
  if (named && !projects.includes(named[1])) return outside(named[1]);
  // A full resource name carries its project with it, whatever --project says.
  for (const value of [...command.operands, ...command.flags.map(([, v]) => v || '')]) {
    for (const [, id] of value.matchAll(PROJECT_REF)) {
      if (!projects.includes(id)) return outside(id);
    }
  }
  if (command.groups.join(' ') === 'projects' && command.verb === 'describe') {
    const other = command.operands.find((id) => !projects.includes(id));
    if (other) return outside(other);
  }
  const pinned = [...argv];
  if (!named) pinned.push(`--project=${projects[0]}`);
  // In the command itself: nothing gcloud reads from anywhere else outranks it.
  pinned.push(`--account=${scope.account}`);
  const nextEnv = environmentFor(env, GCLOUD_ENV, []);
  nextEnv.CLOUDSDK_CORE_DISABLE_PROMPTS = '1';
  return { allowed: true, argv: pinned, env: nextEnv };
}

// ---------------------------------------------------------------- az

const SUBSCRIPTION_REF = /\/subscriptions\/([0-9a-z-]+)/gi;

function azScope(argv, scope, env) {
  const subscriptions = scope?.subscriptions || [];
  if (!subscriptions.length) return no('no Azure subscription is in scope');
  const command = azCommand(argv.slice(1));
  if (command.problem) return no(command.problem);
  const byId = (id) => subscriptions.some((s) => s.id.toLowerCase() === String(id).toLowerCase());
  const inScope = `in scope: ${subscriptions.map((s) => s.name).join(', ')}`;
  const named = flagValues(command.tokens, [AZ_PIN.flag]);
  if (named.length > 1) return no(`name ${AZ_PIN.flag} once`);
  if (named.length && !byId(named[0]) && !subscriptions.some((s) => s.name === named[0])) {
    return no(`the Azure subscription '${short(named[0])}' is not in scope (${inScope})`);
  }
  // A full resource id carries its subscription with it.
  for (const token of command.tokens) {
    for (const [, id] of token.matchAll(SUBSCRIPTION_REF)) {
      if (!byId(id)) return no(`a resource of a subscription that is not in scope is named (${inScope})`);
    }
  }
  let pinned = argv;
  if (!named.length && !AZ_PIN.not_for.includes(command.command)) {
    pinned = [...argv, AZ_PIN.other[command.command] || AZ_PIN.flag, subscriptions[0].id];
  }
  return { allowed: true, argv: pinned, env: environmentFor(env, ['AZURE_CONFIG_DIR'], []) };
}

// ---------------------------------------------------------------- api

// A tool read through its API is in scope when a login for it is found on this
// laptop, unless it was left out by name (aurora setup --without NAME).
function apiScope(argv, scope) {
  if ((scope?.without || []).includes(argv[1])) {
    return no(`${short(argv[1], 24)} was left out of scope on this laptop`);
  }
  return { allowed: true, argv, env: {} };
}

const RULES = { aws: awsScope, kubectl: kubectlScope, gh: ghScope, gcloud: gcloudScope, az: azScope, api: apiScope };

// Returns { allowed, reason } or { allowed: true, argv, env } with the login pinned.
export function apply(argv, scope, env = process.env) {
  const rule = Object.hasOwn(RULES, argv[0]) ? RULES[argv[0]] : null;
  if (!rule) return no('this program has no scope rule');
  // `api` is scoped by the names left out, which are kept beside the programs.
  return rule(argv, argv[0] === 'api' ? scope : scope?.[argv[0]] || null, env);
}
