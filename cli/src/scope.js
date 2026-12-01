// Which of your logins Aurora may read through.
//
// A laptop is often signed in to more than the company's production: a
// client's account, a personal one, another cluster. Setup records the
// profiles, clusters and GitHub owners that are in scope, and a command that
// names anything else is refused here, before it starts. A command that names
// nothing gets the first one in scope, never whatever happens to be current.

import { flagValue, ghWords } from './readonly.js';

const no = (reason) => ({ allowed: false, reason });

function awsScope(argv, scope, env) {
  const profiles = scope?.profiles || [];
  const named = flagValue(argv.slice(1), ['--profile']);
  const nextEnv = { ...env, AWS_PAGER: '', AWS_CLI_AUTO_PROMPT: 'off' };
  for (const name of Object.keys(nextEnv)) {
    if (/^AWS_ENDPOINT_URL/.test(name) || name === 'AWS_CA_BUNDLE') delete nextEnv[name];
  }
  if (named !== null) {
    if (!profiles.includes(named)) {
      return no(`the AWS profile '${named.slice(0, 60)}' is not in scope (in scope: ${profiles.join(', ') || 'none'})`);
    }
    return { allowed: true, argv, env: nextEnv };
  }
  if (!profiles.length) {
    return scope?.environment ? { allowed: true, argv, env: nextEnv } : no('no AWS profile is in scope');
  }
  nextEnv.AWS_PROFILE = profiles[0];
  delete nextEnv.AWS_DEFAULT_PROFILE;
  return { allowed: true, argv, env: nextEnv };
}

function kubectlScope(argv, scope, env) {
  const contexts = scope?.contexts || [];
  if (!contexts.length) return no('no Kubernetes context is in scope');
  const named = flagValue(argv.slice(1), ['--context']);
  if (named !== null) {
    return contexts.includes(named)
      ? { allowed: true, argv, env }
      : no(`the Kubernetes context '${named.slice(0, 60)}' is not in scope (in scope: ${contexts.join(', ')})`);
  }
  return { allowed: true, argv: [argv[0], '--context', contexts[0], ...argv.slice(1)], env };
}

const ownerOf = (slug) => (typeof slug === 'string' ? slug.split('/')[0].toLowerCase() : '');

// The owner (org or user) a gh command reads from, or null when it names none.
function ghOwner(argv) {
  const args = argv.slice(1);
  let repo = flagValue(args, ['--repo', '-R']);
  if (repo === null) {
    const attached = args.find((t) => /^-R./.test(t));
    if (attached) repo = attached.slice(2);
  }
  if (repo !== null) {
    // HOST/OWNER/REPO is also accepted by gh.
    const parts = repo.split('/');
    return (parts.length >= 3 ? parts[parts.length - 2] : parts[0]).toLowerCase();
  }
  const owner = flagValue(args, ['--owner']);
  if (owner !== null) return owner.toLowerCase();
  const { words } = ghWords(args);
  if (words[0] === 'repo' && words[2]) return ownerOf(words[2]);
  if (words[0] === 'api' && words[1]) {
    const match = words[1].replace(/^\/+/, '').match(/^(repos|orgs|users)\/([^/]+)/i);
    return match ? match[2].toLowerCase() : null;
  }
  return null;
}

function ghScope(argv, scope, env) {
  const hosts = scope?.hosts || [];
  if (!hosts.length) return no('no GitHub login is in scope');
  const host = flagValue(argv.slice(1), ['--hostname']);
  if (host !== null && !hosts.includes(host)) {
    return no(`the GitHub host '${host.slice(0, 60)}' is not in scope`);
  }
  const nextEnv = { ...env, GH_PROMPT_DISABLED: '1', GH_NO_UPDATE_NOTIFIER: '1', GH_PAGER: '', NO_COLOR: '1' };
  const { words } = ghWords(argv.slice(1));
  if (words[0] === 'auth') return { allowed: true, argv, env: nextEnv };
  if (scope.all_owners) return { allowed: true, argv, env: nextEnv };
  const owners = (scope.owners || []).map((o) => o.toLowerCase());
  const owner = ghOwner(argv);
  if (owner === null) {
    return no(`name the repository with --repo OWNER/REPO (in scope: ${owners.join(', ') || 'none'})`);
  }
  if (!owners.includes(owner)) {
    return no(`the GitHub owner '${owner.slice(0, 60)}' is not in scope (in scope: ${owners.join(', ') || 'none'})`);
  }
  return { allowed: true, argv, env: nextEnv };
}

const RULES = { aws: awsScope, kubectl: kubectlScope, gh: ghScope };

// Returns { allowed, reason } or { allowed: true, argv, env } with the login pinned.
export function apply(argv, scope, env = process.env) {
  const rule = Object.hasOwn(RULES, argv[0]) ? RULES[argv[0]] : null;
  if (!rule) return no('this program has no scope rule');
  return rule(argv, scope?.[argv[0]] || null, env);
}
