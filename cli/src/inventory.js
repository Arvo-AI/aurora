// Turns what was found on the machine into what Aurora may use.
//
// detect() finds every incident-relevant tool. This file decides which of
// them are in scope and marks each tool `runnable` (it has read-only rules in
// readonly.js and something in scope) so the server knows what it can ask for.
// Tools read through their own API (apirules.js) are reported as one more
// entry, `api`, with one account per tool whose login was found.

import { APIS, PROGRAM as API } from './apirules.js';
import { detect } from './detect.js';
import { RUNNABLE } from './readonly.js';

const list = (value) => (typeof value === 'string'
  ? value.split(',').map((v) => v.trim()).filter(Boolean)
  : null);

const toolOf = (inventory, id) => (inventory.tools || []).find((t) => t.id === id) || null;
const accountsOf = (tool) => (tool && Array.isArray(tool.accounts) ? tool.accounts : []);

// The scope setup picks when nobody says otherwise: what each tool would use
// right now if you typed a command, and nothing else you are signed in to.
// Every tool whose API login is found is used, unless it is left out by name.
export function defaultScope(inventory, options = {}, env = process.env) {
  const all = Boolean(options.allAccounts);
  const without = (list(options.without) || [])
    .filter((name) => RUNNABLE.includes(name) || Object.hasOwn(APIS, name));
  const pick = (id, explicit) => {
    const accounts = accountsOf(toolOf(inventory, id));
    if (explicit) return explicit;
    if (all) return accounts.map((a) => a.name);
    return accounts.filter((a) => a.active).map((a) => a.name);
  };
  const scope = {};
  if (toolOf(inventory, 'aws')) {
    const profiles = pick('aws', list(options.awsProfile));
    scope.aws = { profiles, environment: !profiles.length && Boolean(env.AWS_ACCESS_KEY_ID) };
  }
  if (toolOf(inventory, 'kubectl')) {
    scope.kubectl = { contexts: pick('kubectl', list(options.kubeContext)) };
  }
  const gh = toolOf(inventory, 'gh');
  if (gh) {
    const hosts = accountsOf(gh).map((a) => a.name);
    let owners = list(options.ghOwner);
    if (!owners) {
      const repo = inventory.repo;
      owners = repo && hosts.includes(repo.remote_host) && repo.remote_slug
        ? [repo.remote_slug.split('/')[0]] : [];
    }
    scope.gh = { hosts, owners, all_owners: all && !list(options.ghOwner) };
  }
  const gcloud = toolOf(inventory, 'gcloud');
  if (gcloud) {
    // One account, the one signed in now. Other projects it can read are
    // named with --gcloud-project.
    const active = accountsOf(gcloud).find((a) => a.active) || null;
    scope.gcloud = {
      account: active?.name || null,
      projects: list(options.gcloudProject) || (active?.project ? [active.project] : []),
    };
  }
  const az = toolOf(inventory, 'az');
  if (az) {
    const subscriptions = accountsOf(az).filter((a) => a.id);
    const named = list(options.azSubscription);
    const chosen = named
      ? subscriptions.filter((s) => named.includes(s.name) || named.includes(s.id))
      : subscriptions.filter((s) => all || s.active);
    scope.az = { subscriptions: chosen.map((s) => ({ name: s.name, id: s.id })) };
  }
  for (const name of without) delete scope[name];
  scope.without = without;
  return scope;
}

// A scope chosen earlier, plus the tools this version can use that the scope
// has never said anything about. What was left out by name stays out.
export function withNewTools(earlier, fresh) {
  const without = Array.isArray(earlier.without) ? earlier.without : [];
  const scope = { ...earlier, without };
  for (const [name, value] of Object.entries(fresh)) {
    if (!(name in earlier) && !without.includes(name)) scope[name] = value;
  }
  return scope;
}

function inScope(id, account, scope) {
  if (id === 'aws') return (scope.aws?.profiles || []).includes(account.name);
  if (id === 'kubectl') return (scope.kubectl?.contexts || []).includes(account.name);
  if (id === 'gh') return (scope.gh?.hosts || []).includes(account.name);
  if (id === 'gcloud') return Boolean(scope.gcloud?.account) && scope.gcloud.account === account.name;
  if (id === 'az') return (scope.az?.subscriptions || []).some((s) => s.id === account.id);
  return false;
}

function hasReach(id, scope) {
  if (id === 'aws') return Boolean(scope.aws?.profiles?.length || scope.aws?.environment);
  if (id === 'kubectl') return Boolean(scope.kubectl?.contexts?.length);
  if (id === 'gh') {
    return Boolean(scope.gh?.hosts?.length && (scope.gh.all_owners || scope.gh.owners?.length));
  }
  if (id === 'gcloud') return Boolean(scope.gcloud?.account && scope.gcloud.projects?.length);
  if (id === 'az') return Boolean(scope.az?.subscriptions?.length);
  return false;
}

// One entry for everything read through an API: an account per tool, the way
// aws has an account per profile.
function apiTool(inventory, scope) {
  const without = scope.without || [];
  const accounts = (inventory.apis || []).map((api) => ({
    kind: 'api',
    name: api.id,
    label: api.label,
    host: api.host,
    login_from: api.login_from,
    settings: api.settings,
    in_scope: !without.includes(api.id),
  }));
  if (!accounts.length) return null;
  return {
    id: API,
    category: 'api',
    label: 'Tools read through their API',
    runnable: accounts.some((a) => a.in_scope),
    signed_in: true,
    accounts,
  };
}

// Adds `runnable` to each tool and `in_scope` to each of its accounts.
// On Windows some tools have no executable of their own (az is az.cmd). A
// script like that runs inside cmd.exe, and Aurora never runs a command
// through a shell, so such a tool is found and not run.
const scriptOf = (tool) => {
  const file = String(tool.path || '').split(/[\\/]/).pop();
  return /\.(cmd|bat|ps1)$/i.test(file) ? file : null;
};

export function decorate(inventory, scope) {
  const tools = (inventory.tools || []).filter((tool) => tool.id !== API).map((tool) => {
    const script = RUNNABLE.includes(tool.id) ? scriptOf(tool) : null;
    const runnable = RUNNABLE.includes(tool.id) && !script && hasReach(tool.id, scope);
    const decorated = {
      ...tool,
      runnable,
      accounts: accountsOf(tool).map((a) => ({ ...a, in_scope: inScope(tool.id, a, scope) })),
    };
    if (script) decorated.through_script = script;
    if (tool.id === 'gh' && runnable) {
      decorated.scope = scope.gh.all_owners ? { owners: 'all' } : { owners: scope.gh.owners };
    }
    if (tool.id === 'gcloud' && runnable) decorated.scope = { projects: scope.gcloud.projects };
    return decorated;
  });
  const api = apiTool(inventory, scope);
  if (api) tools.push(api);
  return { ...inventory, tools };
}

export async function collect(scope, options = {}) {
  const found = await detect(options);
  const used = scope || defaultScope(found, options.scopeOptions || {}, options.env || process.env);
  return { inventory: decorate(found, used), scope: used };
}

function runLine(t, scope) {
  if (t.id === 'aws') {
    return `aws: ${scope.aws.profiles.length ? `profile ${scope.aws.profiles.join(', ')}` : 'credentials from the environment'}`;
  }
  if (t.id === 'kubectl') return `kubectl: context ${scope.kubectl.contexts.join(', ')}`;
  if (t.id === 'gcloud') return `gcloud: project ${scope.gcloud.projects.join(', ')} as ${scope.gcloud.account}`;
  if (t.id === 'az') return `az: subscription ${scope.az.subscriptions.map((s) => s.name).join(', ')}`;
  return `gh: ${scope.gh.all_owners ? 'every repository you can read' : `repositories of ${scope.gh.owners.join(', ')}`}`;
}

function idleLine(t) {
  if (t.through_script) {
    return `${t.id}: found, but on Windows it starts through a script (${t.through_script}), which Aurora does not run`;
  }
  if (t.id === 'gh') return 'gh: found, but no repository owner is in scope (pass --gh-owner)';
  if (t.id === 'gcloud') {
    return t.signed_in
      ? 'gcloud: found, but no project is in scope (pass --gcloud-project ID)'
      : 'gcloud: found, but not signed in (gcloud auth login, then aurora setup again)';
  }
  // Say what was found and how to put it in scope, not only that nothing is.
  const names = (t.accounts || []).map((a) => a.name).filter(Boolean);
  const [flag, what] = {
    aws: ['--aws-profile', 'profile'], kubectl: ['--kube-context', 'context'], az: ['--az-subscription', 'subscription'],
  }[t.id];
  return names.length
    ? `${t.id}: found, but no ${what} is in scope (found: ${names.slice(0, 6).join(', ')}; pass ${flag} NAME)`
    : `${t.id}: found, but it has no ${what} to use (set one up, then run aurora setup again)`;
}

// What setup prints: short lists a person can check at a glance.
export function describe(inventory, scope) {
  const tools = inventory.tools || [];
  const programs = tools.filter((t) => RUNNABLE.includes(t.id));
  const apis = accountsOf(toolOf(inventory, API));
  const runs = [
    ...programs.filter((t) => t.runnable).map((t) => runLine(t, scope)),
    // Where the login was found is said, so nobody has to guess what was read.
    ...apis.filter((a) => a.in_scope).map((a) => `${a.label}: its API at ${a.host}, with the login in ${a.login_from.join(' and ')}`),
  ];
  const idle = [
    ...programs.filter((t) => !t.runnable).map(idleLine),
    ...apis.filter((a) => !a.in_scope).map((a) => `${a.label}: a login was found, and it was left out (aurora setup --without with the other names, or none, puts it back)`),
  ];
  const found = tools.filter((t) => !RUNNABLE.includes(t.id) && t.id !== API).map((t) => t.label || t.id);
  const hinted = [...new Set([
    ...(inventory.env_hints || []), ...(inventory.config_hints || []), ...(inventory.mcp_servers || []),
  ].map((h) => h.tool).filter(Boolean))]
    .filter((t) => !tools.some((tool) => tool.id === t) && !apis.some((a) => a.name === t));
  const byName = (a, b) => a.localeCompare(b);
  return { runs, idle, found: found.sort(byName), hinted: hinted.sort(byName), reads_logins: apis.some((a) => a.in_scope) };
}
