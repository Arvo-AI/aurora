// What this laptop will run for Aurora: one read, with no shell.
//
// Aurora's server refuses anything that is not a read before it sends it. This
// file is the laptop's own decision, made again and independently, so a
// compromised or mistaken server still cannot make this machine change
// anything. A command the rules below do not recognise is refused. Nothing is
// ever asked of the person: a command runs or it does not.
//
// Only programs with a list here can run. Every other tool the inventory finds
// is reported to Aurora and left alone.

export const RUNNABLE = ['aws', 'kubectl', 'gh'];

const ok = () => ({ allowed: true, reason: '' });
const no = (reason) => ({ allowed: false, reason });

const flagName = (token) => token.split('=', 1)[0];
const isFlag = (token) => token.startsWith('-') && token !== '-';

// Tokens that are not flags or a flag's value.
function positionals(args, flagsWithValue) {
  const out = [];
  let skip = false;
  for (const token of args) {
    if (skip) { skip = false; continue; }
    if (isFlag(token)) {
      skip = !token.includes('=') && flagsWithValue.has(token);
      continue;
    }
    out.push(token);
  }
  return out;
}

// The value of --flag value or --flag=value, or null.
export function flagValue(args, names) {
  for (let i = 0; i < args.length; i += 1) {
    const token = args[i];
    for (const name of names) {
      if (token === name) return i + 1 < args.length ? args[i + 1] : '';
      if (token.startsWith(`${name}=`)) return token.slice(name.length + 1);
    }
  }
  return null;
}

const CREDENTIAL_WORDS = new Set([
  'key', 'keys', 'secret', 'secrets', 'credential', 'credentials', 'password', 'passwords',
  'token', 'tokens', 'login', 'sas',
]);

function readsLocalFile(args) {
  return args.some((t) => /(^|=)fileb?:\/\//.test(t));
}

// ---------------------------------------------------------------- aws

const AWS_GLOBAL_VALUE_FLAGS = new Set([
  '--profile', '--region', '--output', '--query', '--color', '--cli-read-timeout',
  '--cli-connect-timeout', '--cli-binary-format', '--endpoint-url', '--ca-bundle',
]);
const AWS_REFUSED_FLAGS = new Map([
  ['--endpoint-url', 'the endpoint is fixed by your own login'],
  ['--no-verify-ssl', 'TLS checks stay on'],
  ['--ca-bundle', 'TLS checks stay as configured'],
  ['--debug', 'debug output includes request signing details'],
  ['--cli-auto-prompt', 'it waits for input'],
  ['--with-decryption', 'it returns a decrypted secret'],
  ['--follow', 'it never finishes'],
]);
const AWS_READ_VERB = /^(describe|list|get|batch-get|batch-describe|lookup|search|filter|head|check|simulate)(-|$)/;
// Reads of what a system stores, not of how it is doing.
const AWS_DATA_READS = new Set([
  'dynamodb get-item', 'dynamodb batch-get-item', 'dynamodb query', 'dynamodb scan',
  's3api get-object', 's3api get-object-torrent', 's3api select-object-content',
  'kinesis get-records', 'athena get-query-results', 'sqs receive-message',
  'glacier get-job-output', 'apigateway get-export', 'apigateway get-sdk',
  'iot-data get-thing-shadow', 'appconfig get-configuration',
  'appconfigdata get-latest-configuration', 'mediastore-data get-object',
  'ebs get-snapshot-block', 'codeartifact get-package-version-asset',
  'kinesis-video-media get-media', 'kinesis-video-archived-media get-clip',
  'omics get-read-set', 'omics get-reference', 'workmailmessageflow get-raw-message-content',
  'lightsail get-instance-access-details', 'gamelift get-instance-access',
  'ec2 get-password-data', 'backupstorage get-chunk',
]);

// The aws CLI accepts a shortened global flag (--endpoint for --endpoint-url).
// A shortened one would slip past every check on the full name, so it is refused.
export const AWS_GLOBAL_FLAGS = [
  '--profile', '--region', '--output', '--query', '--color', '--debug', '--endpoint-url',
  '--no-verify-ssl', '--no-paginate', '--no-sign-request', '--ca-bundle', '--cli-read-timeout',
  '--cli-connect-timeout', '--cli-binary-format', '--no-cli-pager', '--cli-auto-prompt',
  '--no-cli-auto-prompt', '--version',
];

function awsAbbreviation(token) {
  const name = flagName(token);
  if (!name.startsWith('--') || name.length < 3) return '';
  return AWS_GLOBAL_FLAGS.find((full) => full !== name && full.startsWith(name)) || '';
}

function awsRejection(args) {
  for (const token of args) {
    const reason = AWS_REFUSED_FLAGS.get(flagName(token));
    if (reason) return `${flagName(token)} is refused: ${reason}`;
    const full = awsAbbreviation(token);
    if (full) return `write ${full} in full: shortened flags are refused`;
  }
  if (readsLocalFile(args)) return 'reading a local file into the command is refused';
  const words = positionals(args, AWS_GLOBAL_VALUE_FLAGS);
  if (words.length < 2) return 'an aws command needs a service and an operation';
  const [service, operation] = words;
  if (!/^[a-z0-9-]+$/.test(service) || !/^[a-z0-9-]+$/.test(operation)) {
    return 'the service or operation name is not recognised';
  }
  if (service === 's3') {
    return operation === 'ls' ? '' : `'aws s3 ${operation}' is not a read this laptop runs`;
  }
  if (service === 'configure') {
    return operation === 'list' || operation === 'list-profiles'
      ? '' : `'aws configure ${operation}' is not allowed`;
  }
  if (service === 'logs' && operation === 'tail') return '';
  if (!AWS_READ_VERB.test(operation)) return `'${operation}' is not a read operation`;
  if (AWS_DATA_READS.has(`${service} ${operation}`)) {
    return `'aws ${service} ${operation}' returns stored data or access details, which Aurora does not read`;
  }
  if (operation.split('-').some((w) => CREDENTIAL_WORDS.has(w))) {
    return 'it returns a credential, key, secret or token';
  }
  // The last word of a streaming read is a file to write. Parameters are all
  // --name value, so a trailing bare path is refused rather than guessed at.
  const last = args[args.length - 1];
  const beforeLast = args[args.length - 2] || '';
  if (!isFlag(last) && !isFlag(beforeLast) && /^(\/|~|\.)/.test(last)) {
    return 'a trailing file path is refused';
  }
  return '';
}

// ---------------------------------------------------------------- kubectl

const KUBECTL_VALUE_FLAGS = new Set([
  '--context', '-n', '--namespace', '-o', '--output', '-l', '--selector', '--field-selector',
  '--sort-by', '--tail', '--since', '--since-time', '-c', '--container', '--request-timeout',
  '--chunk-size', '--limit-bytes', '--max-log-requests', '--template', '--raw', '--subresource',
  '--kubeconfig', '--server', '-s', '--token', '--as', '--as-group', '--as-uid', '--user',
  '--cluster', '--cache-dir', '--log-file', '--log-dir', '--profile', '--profile-output',
  '--for', '--timeout', '-f', '--filename', '-k', '--kustomize', '--output-directory',
  '--types', '--api-group', '--verbs', '--label-columns', '-L', '--pod-running-timeout',
]);
const KUBECTL_REFUSED_FLAGS = new Map([
  ['--kubeconfig', 'this laptop uses its own kubeconfig'],
  ['--server', 'the cluster is fixed by your own kubeconfig'],
  ['-s', 'the cluster is fixed by your own kubeconfig'],
  ['--token', 'credentials come from your own login'],
  ['--as', 'impersonation is not allowed'],
  ['--as-group', 'impersonation is not allowed'],
  ['--as-uid', 'impersonation is not allowed'],
  ['--user', 'credentials come from your own login'],
  ['--cluster', 'the cluster is chosen with --context'],
  ['--client-certificate', 'credentials come from your own login'],
  ['--client-key', 'credentials come from your own login'],
  ['--certificate-authority', 'TLS checks stay as configured'],
  ['--insecure-skip-tls-verify', 'TLS checks stay on'],
  ['--username', 'credentials come from your own login'],
  ['--password', 'credentials come from your own login'],
  ['--cache-dir', 'it writes files outside the scratch folder'],
  ['--log-file', 'it writes a file'],
  ['--log-dir', 'it writes files'],
  ['--profile', 'it writes a file'],
  ['--profile-output', 'it writes a file'],
  ['--output-directory', 'it writes files'],
  ['-f', 'reading local files, or following output, is refused'],
  ['--filename', 'reading local files is refused'],
  ['-k', 'reading local files is refused'],
  ['--kustomize', 'reading local files is refused'],
  ['--follow', 'it never finishes'],
  ['-w', 'it never finishes'],
  ['--watch', 'it never finishes'],
  ['--watch-only', 'it never finishes'],
]);
const KUBECTL_READS = new Set([
  'get', 'describe', 'logs', 'top', 'version', 'api-resources', 'api-versions', 'explain', 'events',
]);
const KUBECTL_CONFIG_READS = new Set([
  'view', 'get-contexts', 'current-context', 'get-clusters', 'get-users',
]);
const KUBECTL_RAW_PREFIXES = [
  '/healthz', '/readyz', '/livez', '/version', '/apis/metrics.k8s.io',
  '/apis/custom.metrics.k8s.io', '/apis/external.metrics.k8s.io',
];

// `secret`, `secrets`, `secret/name`, `pods,secrets`, `secrets.v1`.
function namesSecrets(word) {
  return word.split(',').some((part) => /^secrets?$/i.test(part.split('/')[0].split('.')[0]));
}

// Single-letter flags can be joined (-Aw) and can carry their value with no
// space (-shttps://...). Each letter is read the way kubectl reads it.
const KUBECTL_SHORT_WITH_VALUE = new Set(['n', 'o', 'l', 'c', 'L', 's', 'f', 'k']);

function kubectlShortRejection(token) {
  if (!/^-[^-]/.test(token)) return '';
  const letters = token.split('=', 1)[0];
  for (let i = 1; i < letters.length; i += 1) {
    const flag = `-${letters[i]}`;
    const reason = KUBECTL_REFUSED_FLAGS.get(flag);
    if (reason) return `${flag} is refused: ${reason}`;
    if (KUBECTL_SHORT_WITH_VALUE.has(letters[i])) break;
  }
  return '';
}

function kubectlRejection(args) {
  const turnedOff = (token) => /=(false|0)$/i.test(token);
  for (const token of args) {
    const name = flagName(token);
    const reason = KUBECTL_REFUSED_FLAGS.get(name) ? `${name} is refused: ${KUBECTL_REFUSED_FLAGS.get(name)}`
      : kubectlShortRejection(token);
    if (reason && !(turnedOff(token) && /watch|follow|^-w/.test(name))) return reason;
  }
  const words = positionals(args, KUBECTL_VALUE_FLAGS);
  if (!words.length) return 'no kubectl command was given';
  const [verb, ...rest] = words;
  const raw = flagValue(args, ['--raw']);
  if (raw !== null) {
    if (verb !== 'get') return '--raw is only allowed with get';
    const path = raw.split('?')[0];
    return KUBECTL_RAW_PREFIXES.some((p) => path === p || path.startsWith(`${p}/`))
      ? '' : '--raw is limited to health, version and metrics paths';
  }
  if (verb === 'config') {
    return KUBECTL_CONFIG_READS.has(rest[0])
      ? '' : `'kubectl config ${rest[0] || ''}' is not a read`.replace("  '", "'");
  }
  if (verb === 'auth') {
    return rest[0] === 'can-i' || rest[0] === 'whoami' ? '' : `'kubectl auth ${rest[0] || ''}' is not a read`;
  }
  if (verb === 'cluster-info') {
    return rest.length ? `'kubectl cluster-info ${rest[0]}' is not allowed` : '';
  }
  if (verb === 'rollout') {
    // `rollout status` waits for the rollout to finish, which a stuck one never does.
    return rest[0] === 'history' ? '' : `'kubectl rollout ${rest[0] || ''}' is not a read that answers at once`;
  }
  if (!KUBECTL_READS.has(verb)) return `'kubectl ${verb}' is not a read this laptop runs`;
  if ((verb === 'get' || verb === 'describe') && rest.some(namesSecrets)) {
    return 'it returns a credential, key, secret or token';
  }
  return '';
}

// ---------------------------------------------------------------- gh

const GH_READS = {
  pr: ['list', 'view', 'status', 'diff', 'checks'],
  issue: ['list', 'view', 'status'],
  run: ['list', 'view'],
  workflow: ['list', 'view'],
  release: ['list', 'view'],
  repo: ['list', 'view'],
  search: ['code', 'commits', 'issues', 'prs', 'repos'],
  label: ['list'],
  ruleset: ['list', 'view', 'check'],
  cache: ['list'],
  auth: ['status'],
};
const GH_API_WRITE_FLAGS = new Set(['-X', '--method', '-f', '--raw-field', '-F', '--field', '--input']);
export const GH_VALUE_FLAGS = new Set([
  '-R', '--repo', '-L', '--limit', '--json', '-q', '--jq', '-t', '--template', '-s', '--state',
  '-B', '--base', '-H', '--head', '-b', '--branch', '--workflow', '-e', '--event', '-u', '--user',
  '-a', '--assignee', '-A', '--author', '-l', '--label', '-S', '--search', '--hostname', '--header',
  '--cache', '-j', '--job', '--status', '--commit', '--created', '--owner', '--language', '--sort',
  '--order', '--match', '--visibility', '--topic', '--milestone', '--app', '--mention', '--attempt',
]);

// `-w` is --web everywhere except `gh run list`, where it names a workflow.
export function ghWords(args) {
  const withValue = new Set(GH_VALUE_FLAGS);
  const probe = positionals(args, new Set([...withValue, '-w']));
  const workflowFlag = probe[0] === 'run' && probe[1] === 'list';
  if (workflowFlag) withValue.add('-w');
  return { words: positionals(args, withValue), workflowFlag };
}

function ghRejection(args) {
  const { words, workflowFlag } = ghWords(args);
  if (!words.length) return 'no gh command was given';
  for (const token of args) {
    const name = flagName(token);
    if (name === '--web' || (/^-w/.test(token) && !workflowFlag)) return 'it opens a browser';
    if (name === '--show-token') return 'it prints a token';
  }
  const [group, action] = words;
  if (group === 'api') {
    for (const token of args) {
      const name = flagName(token);
      // -Xpost and -ftitle=x are the same flags with the value attached.
      if (GH_API_WRITE_FLAGS.has(name) || /^-[XfF]/.test(token)) {
        return `'gh api' with ${name.slice(0, 2) === '--' ? name.slice(0, 12) : name.slice(0, 2)} can change data; only a plain GET is allowed`;
      }
    }
    if (!action) return "'gh api' needs an endpoint";
    if (action.includes('://')) return "'gh api' takes a path, not a full URL";
    if (action.replace(/^\/+/, '').toLowerCase().startsWith('graphql')) {
      return "'gh api graphql' can run mutations";
    }
    return '';
  }
  if (group === 'status' && words.length === 1) return '';
  const allowed = GH_READS[group];
  if (!allowed) return `'gh ${group.slice(0, 24)}' is not a read this laptop runs`;
  if (!action) return `'gh ${group}' needs a subcommand`;
  if (!allowed.includes(action)) return `'gh ${group} ${action.slice(0, 24)}' is not a read`;
  if (group === 'auth' && args.some((t) => /^-t/.test(t))) return 'it prints a token';
  return '';
}

// ---------------------------------------------------------------- entry

const RULES = { aws: awsRejection, kubectl: kubectlRejection, gh: ghRejection };

// argv is the argument list exactly as it will be started. Returns
// { allowed, reason }.
export function check(argv) {
  if (!Array.isArray(argv) || !argv.length || !argv.every((t) => typeof t === 'string')) {
    return no('the command is not a list of words');
  }
  if (argv.length > 200 || argv.some((t) => t.length > 8192 || t.includes('\0'))) {
    return no('the command is too long');
  }
  const [program, ...args] = argv;
  const rule = Object.hasOwn(RULES, program) ? RULES[program] : null;
  if (!rule) {
    return no(`'${String(program).slice(0, 40)}' is not a program this laptop runs for Aurora`);
  }
  const reason = rule(args);
  return reason ? no(reason) : ok();
}
