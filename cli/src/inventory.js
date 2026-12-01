// Turns what was found on the machine into what Aurora may use.
//
// detect() finds every incident-relevant tool. This file decides which of
// them are in scope and marks each tool `runnable` (it has read-only rules in
// readonly.js and something in scope) so the server knows what it can ask for.

import { detect } from './detect.js';
import { RUNNABLE } from './readonly.js';

const list = (value) => (typeof value === 'string'
  ? value.split(',').map((v) => v.trim()).filter(Boolean)
  : null);

const toolOf = (inventory, id) => (inventory.tools || []).find((t) => t.id === id) || null;
const accountsOf = (tool) => (tool && Array.isArray(tool.accounts) ? tool.accounts : []);

// The scope setup picks when nobody says otherwise: what each tool would use
// right now if you typed a command, and nothing else you are signed in to.
export function defaultScope(inventory, options = {}, env = process.env) {
  const all = Boolean(options.allAccounts);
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
  return scope;
}

function inScope(id, account, scope) {
  if (id === 'aws') return (scope.aws?.profiles || []).includes(account.name);
  if (id === 'kubectl') return (scope.kubectl?.contexts || []).includes(account.name);
  if (id === 'gh') return (scope.gh?.hosts || []).includes(account.name);
  return false;
}

function hasReach(id, scope) {
  if (id === 'aws') return Boolean(scope.aws?.profiles?.length || scope.aws?.environment);
  if (id === 'kubectl') return Boolean(scope.kubectl?.contexts?.length);
  if (id === 'gh') {
    return Boolean(scope.gh?.hosts?.length && (scope.gh.all_owners || scope.gh.owners?.length));
  }
  return false;
}

// Adds `runnable` to each tool and `in_scope` to each of its accounts.
export function decorate(inventory, scope) {
  const tools = (inventory.tools || []).map((tool) => {
    const runnable = RUNNABLE.includes(tool.id) && hasReach(tool.id, scope);
    const decorated = {
      ...tool,
      runnable,
      accounts: accountsOf(tool).map((a) => ({ ...a, in_scope: inScope(tool.id, a, scope) })),
    };
    if (tool.id === 'gh' && runnable) {
      decorated.scope = scope.gh.all_owners ? { owners: 'all' } : { owners: scope.gh.owners };
    }
    return decorated;
  });
  return { ...inventory, tools };
}

export async function collect(scope, options = {}) {
  const found = await detect(options);
  const used = scope || defaultScope(found, options.scopeOptions || {}, options.env || process.env);
  return { inventory: decorate(found, used), scope: used };
}

// What setup prints: three short lists a person can check at a glance.
export function describe(inventory, scope) {
  const tools = inventory.tools || [];
  const runs = tools.filter((t) => t.runnable).map((t) => {
    if (t.id === 'aws') {
      return `aws: ${scope.aws.profiles.length ? `profile ${scope.aws.profiles.join(', ')}` : 'credentials from the environment'}`;
    }
    if (t.id === 'kubectl') return `kubectl: context ${scope.kubectl.contexts.join(', ')}`;
    return `gh: ${scope.gh.all_owners ? 'every repository you can read' : `repositories of ${scope.gh.owners.join(', ')}`}`;
  });
  const idle = tools.filter((t) => RUNNABLE.includes(t.id) && !t.runnable).map((t) => {
    if (t.id === 'gh') return 'gh: found, but no repository owner is in scope (pass --gh-owner)';
    return `${t.id}: found, but nothing is in scope`;
  });
  const found = tools.filter((t) => !RUNNABLE.includes(t.id)).map((t) => t.label || t.id);
  const hinted = [...new Set([
    ...(inventory.env_hints || []), ...(inventory.config_hints || []), ...(inventory.mcp_servers || []),
  ].map((h) => h.tool).filter(Boolean))].filter((t) => !tools.some((tool) => tool.id === t));
  const byName = (a, b) => a.localeCompare(b);
  return { runs, idle, found: found.sort(byName), hinted: hinted.sort(byName) };
}
