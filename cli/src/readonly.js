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
//
// The rules read a command the way the program itself will, and where the two
// could disagree the command is refused instead of guessed at:
//   - the words that name the command come first and next to each other, so a
//     flag in front of them cannot swallow one (`kubectl --image get run x` is
//     `run`, not `get`);
//   - a one-letter flag stands by itself with its value as the next word, so
//     letters cannot hide in a cluster (`gh api -iXDELETE`);
//   - every flag is checked wherever it appears, including where these rules
//     would have read it as another flag's value.
//
// server/services/laptop/readonly.py holds the same rules. Both run the cases
// in cli/test/vectors.json.

import { apiRejection } from './apirules.js';
import { azRejection, gcloudRejection } from './cloudrules.js';

// Programs with rules here. `api` is not one of them: it is the laptop itself
// making one listed request to a tool's web API (apirules.js).
export const RUNNABLE = ['aws', 'kubectl', 'gh', 'gcloud', 'az'];

const ok = () => ({ allowed: true, reason: '' });
const no = (reason) => ({ allowed: false, reason });

const flagName = (token) => token.split('=', 1)[0];
const isFlag = (token) => token.startsWith('-') && token !== '-';
const short = (text, n = 40) => String(text).slice(0, n);

// Every value given for one of `names`, in order: --flag value and --flag=value.
export function flagValues(args, names) {
  const out = [];
  for (let i = 0; i < args.length; i += 1) {
    const token = args[i];
    for (const name of names) {
      if (token === name) out.push(i + 1 < args.length ? args[i + 1] : '');
      else if (token.startsWith(`${name}=`)) out.push(token.slice(name.length + 1));
    }
  }
  return out;
}

// The value of --flag value or --flag=value, or null.
export function flagValue(args, names) {
  const values = flagValues(args, names);
  return values.length ? values[0] : null;
}

const CREDENTIAL_WORDS = new Set([
  'key', 'keys', 'secret', 'secrets', 'credential', 'credentials', 'password', 'passwords',
  'token', 'tokens', 'login', 'sas',
]);

function readsLocalFile(args) {
  return args.some((t) => /(^|=)fileb?:\/\//.test(t));
}

// `..` as a whole path segment, or a path under the home folder.
const leavesFolder = (token) => /(^|[/=])\.\.(\/|$)/.test(token) || /(^|=)~/.test(token);

// -Aw, -ojson, -iXDELETE, -RAcme/api. A negative number (-1) is a value.
function joinedShortFlag(args) {
  return args.find((t) => /^-[^-\d]/.test(t) && t.length > 2) || '';
}

const SEPARATE = 'write each one-letter flag by itself with its value as the next word';

// ---------------------------------------------------------------- aws

const AWS_GLOBAL_VALUE_FLAGS = new Set([
  '--profile', '--region', '--output', '--query', '--color', '--cli-read-timeout',
  '--cli-connect-timeout', '--cli-binary-format', '--cli-error-format', '--endpoint-url',
  '--ca-bundle',
]);
const AWS_GLOBAL_SWITCHES = new Set([
  '--debug', '--no-verify-ssl', '--no-paginate', '--no-sign-request', '--no-cli-pager',
  '--cli-auto-prompt', '--no-cli-auto-prompt', '--version',
]);
// The aws CLI accepts a shortened flag (--endpoint for --endpoint-url,
// --with-decrypt for --with-decryption). A shortened one would slip past every
// check on the full name, so it is refused.
export const AWS_GLOBAL_FLAGS = [...AWS_GLOBAL_VALUE_FLAGS, ...AWS_GLOBAL_SWITCHES];
const AWS_REFUSED_FLAGS = new Map([
  ['--endpoint-url', 'the endpoint is fixed by your own login'],
  ['--no-verify-ssl', 'TLS checks stay on'],
  ['--ca-bundle', 'TLS checks stay as configured'],
  ['--debug', 'debug output includes request signing details'],
  ['--cli-auto-prompt', 'it waits for input'],
  ['--with-decryption', 'it returns a decrypted secret'],
  ['--cli-input-json', 'it sets parameters these checks never see'],
  ['--cli-input-yaml', 'it sets parameters these checks never see'],
  ['--follow', 'it never finishes'],
]);
const AWS_READ_VERB = /^(describe|list|get|batch-get|batch-describe|lookup|search|filter|head|check|simulate)(-|$)/;
// Reads of what a system stores, not of how it is doing.
const AWS_DATA_READS = new Set([
  'dynamodb get-item', 'dynamodb batch-get-item', 'dynamodb query', 'dynamodb scan',
  's3api select-object-content', 'kinesis get-records', 'athena get-query-results',
  'sqs receive-message', 'lightsail get-instance-access-details', 'gamelift get-instance-access',
  'ec2 get-password-data', 'backupstorage get-chunk', 'glue get-connection',
  'glue get-connections', 'amplify get-app', 'amplify get-branch', 'amplify list-apps',
  'amplify list-branches',
]);
// Reads whose answer the aws CLI writes to a file named by a bare last word.
// This is every operation with a read verb and a blob body in the service
// definitions of aws-cli 2.36.2 (the rule the CLI itself uses to add the file
// argument). A release that adds one needs it added here; the bare-word and
// path checks below are the backstop until then.
const AWS_FILE_READS = new Set([
  'agenttoolkit get-skill-file', 'apigateway get-export', 'apigateway get-sdk',
  'appconfig get-configuration', 'appconfig get-hosted-configuration-version',
  'appconfigdata get-latest-configuration', 'appsync get-introspection-schema',
  'cloudfront get-connection-function', 'cloudfront get-function',
  'codeartifact get-package-version-asset', 'codeguruprofiler get-profile',
  'datazone get-lineage-event', 'ebs get-snapshot-block', 'geo-maps get-glyphs',
  'geo-maps get-sprites', 'geo-maps get-static-map', 'geo-maps get-style-descriptor',
  'geo-maps get-tile', 'glacier get-job-output', 'iot-data get-thing-shadow',
  'iotwireless get-position-estimate', 'iotwireless get-resource-position',
  'kinesis-video-archived-media get-clip',
  'kinesis-video-archived-media get-media-for-fragment-list', 'kinesis-video-media get-media',
  'lakeformation get-work-unit-results', 'location get-map-glyphs', 'location get-map-sprites',
  'location get-map-style-descriptor', 'location get-map-tile',
  'medialive describe-input-device-thumbnail', 'mediastore-data get-object',
  'medical-imaging get-image-frame', 'medical-imaging get-image-set-metadata',
  'omics get-read-set', 'omics get-reference', 's3api get-object',
  's3api get-object-annotation', 's3api get-object-torrent',
  'sagemaker-geospatial get-tile', 'schemas get-code-binding-source',
  'tnb get-sol-function-package-content', 'tnb get-sol-function-package-descriptor',
  'tnb get-sol-network-package-content', 'tnb get-sol-network-package-descriptor',
  'workmailmessageflow get-raw-message-content',
]);

function awsFlagRejection(token) {
  if (!token.startsWith('--')) return '';
  const name = flagName(token);
  if (name.length < 3) return '';
  for (const [full, reason] of AWS_REFUSED_FLAGS) {
    if (full === name) return `${name} is refused: ${reason}`;
    if (full.startsWith(name)) return `${name} is refused: the aws CLI reads it as ${full}`;
  }
  const full = AWS_GLOBAL_FLAGS.find((f) => f !== name && f.startsWith(name));
  return full ? `write ${full} in full: shortened flags are refused` : '';
}

// The service and operation, which follow only flags the aws CLI itself knows
// and stand next to each other. Any other flag in front could take one of them
// as its value.
function awsCommand(args) {
  let i = 0;
  while (i < args.length && isFlag(args[i])) {
    const name = flagName(args[i]);
    if (AWS_GLOBAL_VALUE_FLAGS.has(name)) i += args[i].includes('=') ? 1 : 2;
    else if (AWS_GLOBAL_SWITCHES.has(name)) i += 1;
    else return { problem: `put the service and operation first: ${short(name)} cannot come before them` };
  }
  const service = args[i];
  const operation = args[i + 1];
  if (service === undefined || operation === undefined) {
    return { problem: 'an aws command needs a service and an operation' };
  }
  if (isFlag(operation)) return { problem: 'name the operation right after the service' };
  return { service, operation, rest: args.slice(i + 2) };
}

function awsRejection(args) {
  for (const token of args) {
    const reason = awsFlagRejection(token);
    if (reason) return reason;
  }
  if (flagValues(args, ['--profile']).length > 1) return 'name --profile once';
  if (readsLocalFile(args)) return 'reading a local file into the command is refused';
  const command = awsCommand(args);
  if (command.problem) return command.problem;
  const { service, operation, rest } = command;
  if (!/^[a-z0-9-]+$/.test(service) || !/^[a-z0-9-]+$/.test(operation)) {
    return 'the service or operation name is not recognised';
  }
  if (rest.some(leavesFolder)) return 'a path that leaves the working folder is refused';
  if (service === 's3') {
    return operation === 'ls' ? '' : `'aws s3 ${operation}' is not a read this laptop runs`;
  }
  if (service === 'configure') {
    return operation === 'list' || operation === 'list-profiles'
      ? '' : `'aws configure ${operation}' is not allowed`;
  }
  if (service === 'logs' && operation === 'tail') return '';
  if (!AWS_READ_VERB.test(operation)) return `'${operation}' is not a read operation`;
  const named = `${service} ${operation}`;
  if (AWS_DATA_READS.has(named) || AWS_FILE_READS.has(named)) {
    return `'aws ${named}' returns stored data or access details, which Aurora does not read`;
  }
  if (operation.split('-').some((w) => CREDENTIAL_WORDS.has(w))) {
    return 'it returns a credential, key, secret or token';
  }
  // Parameters are all --name value. A bare word that follows no flag is a
  // file to write, and so is a path that follows another bare word.
  for (let i = 0; i < rest.length; i += 1) {
    if (isFlag(rest[i])) continue;
    if (i === 0) return 'a bare word after the operation is refused: parameters are --name value';
    if (!isFlag(rest[i - 1]) && /^(\/|~|\.)/.test(rest[i])) return 'a trailing file path is refused';
  }
  return '';
}

// ---------------------------------------------------------------- kubectl

// Flags of kubectl itself, known to it before it knows the command. Only these
// may come before the command.
const KUBECTL_LEADING_FLAGS = new Set(['--context', '-n', '--namespace', '--request-timeout']);
const KUBECTL_REFUSED_FLAGS = new Map([
  ['--kubeconfig', 'this laptop uses its own kubeconfig'],
  ['--kuberc', 'this laptop uses its own settings'],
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
  ['--tls-server-name', 'TLS checks stay as configured'],
  ['--insecure-skip-tls-verify', 'TLS checks stay on'],
  ['--insecure-skip-tls-verify-backend', 'TLS checks stay on'],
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
  ['--template', 'it reads a template from a file; write it inline with -o go-template=...'],
  ['--flatten', 'it prints the credentials stored in the kubeconfig'],
  ['--follow', 'it never finishes'],
  ['-w', 'it never finishes'],
  ['--watch', 'it never finishes'],
  ['--watch-only', 'it never finishes'],
]);
const KUBECTL_READS = new Set([
  'get', 'describe', 'logs', 'top', 'version', 'api-resources', 'api-versions', 'explain', 'events',
]);
// `config view` is left out: even with its redaction it prints what the
// kubeconfig stores for each login, which can include a token or client secret.
const KUBECTL_CONFIG_READS = new Set(['get-contexts', 'current-context', 'get-clusters', 'get-users']);
const KUBECTL_RAW_PREFIXES = [
  '/healthz', '/readyz', '/livez', '/version', '/apis/metrics.k8s.io',
  '/apis/custom.metrics.k8s.io', '/apis/external.metrics.k8s.io',
];
// What -o may name. Every form that reads its template from a file
// (jsonpath-file=, go-template-file=, custom-columns-file=, templatefile=)
// prints that file, so only these are allowed.
const KUBECTL_OUTPUTS = new Set(['json', 'yaml', 'wide', 'name', 'plaintext', 'plaintext-openapiv2']);
const KUBECTL_INLINE_OUTPUTS = ['jsonpath=', 'jsonpath-as-json=', 'custom-columns=', 'go-template='];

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

// `secret`, `secrets`, `secret/name`, `pods,secrets`, `secrets.v1`.
function namesSecrets(word) {
  return word.split(',').some((part) => /^secrets?$/i.test(part.split('/')[0].split('.')[0]));
}

function kubectlCommand(args) {
  let i = 0;
  while (i < args.length && isFlag(args[i])) {
    const name = flagName(args[i]);
    if (!KUBECTL_LEADING_FLAGS.has(name)) {
      return { problem: `put the command first: only --context and -n may come before it, not ${short(name)}` };
    }
    i += args[i].includes('=') ? 1 : 2;
  }
  if (i >= args.length) return { problem: 'no kubectl command was given' };
  return { verb: args[i], rest: args.slice(i + 1) };
}

function kubectlOutputRejection(args) {
  for (const value of flagValues(args, ['-o', '--output'])) {
    const inline = KUBECTL_INLINE_OUTPUTS.some((p) => value.startsWith(p) && value.length > p.length);
    if (!KUBECTL_OUTPUTS.has(value) && !inline) {
      return `-o ${short(value)} is refused: use json, yaml, wide, name, or an inline jsonpath=, custom-columns= or go-template=`;
    }
  }
  return '';
}

function kubectlRawRejection(args, verb) {
  const paths = flagValues(args, ['--raw']);
  if (!paths.length) return null;
  if (verb !== 'get') return '--raw is only allowed with get';
  if (paths.length > 1) return 'name --raw once';
  const path = paths[0].split('?')[0];
  if (leavesFolder(path) || /[%\\]/.test(path) || path.includes('//')) {
    return '--raw takes a plain path: no .., no encoded characters';
  }
  return KUBECTL_RAW_PREFIXES.some((p) => path === p || path.startsWith(`${p}/`))
    ? '' : '--raw is limited to health, version and metrics paths';
}

function kubectlRejection(args) {
  const joined = joinedShortFlag(args);
  if (joined) return `${short(joined, 12)} is refused: ${SEPARATE} (-n kube-system, -o json)`;
  if (args.includes('--')) return 'a command after -- is refused';
  const turnedOff = (token) => /=(false|0)$/i.test(token);
  for (const token of args) {
    const name = flagName(token);
    const reason = KUBECTL_REFUSED_FLAGS.get(name);
    if (reason && !(turnedOff(token) && /^--(watch|watch-only|follow)$/.test(name))) {
      return `${name} is refused: ${reason}`;
    }
  }
  if (flagValues(args, ['--context']).length > 1) return 'name --context once';
  const command = kubectlCommand(args);
  if (command.problem) return command.problem;
  const { verb, rest } = command;
  const output = kubectlOutputRejection(args);
  if (output) return output;
  const raw = kubectlRawRejection(args, verb);
  if (raw !== null) return raw;
  const sub = rest[0] && !isFlag(rest[0]) ? rest[0] : '';
  if (verb === 'config') {
    return KUBECTL_CONFIG_READS.has(sub) ? '' : `'kubectl config ${short(sub, 24)}' is not a read this laptop runs`.replace(" '", "'");
  }
  if (verb === 'auth') {
    return sub === 'can-i' || sub === 'whoami' ? '' : `'kubectl auth ${short(sub, 24)}' is not a read`;
  }
  if (verb === 'cluster-info') {
    // `cluster-info dump` is found by kubectl wherever the word stands.
    const words = positionals(rest, KUBECTL_LEADING_FLAGS);
    return words.length ? `'kubectl cluster-info ${short(words[0], 24)}' is not allowed` : '';
  }
  if (verb === 'rollout') {
    // `rollout status` waits for the rollout to finish, which a stuck one never does.
    return sub === 'history' ? '' : `'kubectl rollout ${short(sub, 24)}' is not a read that answers at once`;
  }
  if (!KUBECTL_READS.has(verb)) return `'kubectl ${short(verb, 24)}' is not a read this laptop runs`;
  if (verb === 'get' || verb === 'describe') {
    // Every bare word is checked, not only the ones that look like a resource:
    // which words are a flag's value is kubectl's call, not ours. A namespace is
    // the one value that is skipped, since -n is known to kubectl everywhere,
    // unless -n is itself the value of the flag in front of it (-L -n secrets).
    for (let i = 0; i < rest.length; i += 1) {
      const afterNamespace = i > 0 && (rest[i - 1] === '-n' || rest[i - 1] === '--namespace')
        && !(i > 1 && isFlag(rest[i - 2]) && !rest[i - 2].includes('='));
      if (!isFlag(rest[i]) && !afterNamespace && namesSecrets(rest[i])) {
        return 'it returns a credential, key, secret or token';
      }
    }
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
// Every flag `gh api` may be given, and whether it takes a value. Anything
// else is refused, so a flag gh adds later cannot turn a GET into a write.
const GH_API_FLAGS = new Map([
  ['-i', false], ['--include', false], ['--paginate', false], ['--slurp', false], ['--silent', false],
  ['-q', true], ['--jq', true], ['-t', true], ['--template', true], ['--cache', true],
  ['--hostname', true], ['-H', true], ['--header', true], ['-p', true], ['--preview', true],
]);
const GH_API_HEADERS = /^(accept|x-github-api-version)\s*:/i;
export const GH_VALUE_FLAGS = new Set([
  '-R', '--repo', '-L', '--limit', '--json', '-q', '--jq', '-t', '--template', '-s', '--state',
  '-B', '--base', '-H', '--head', '-b', '--branch', '--workflow', '-e', '--event', '-u', '--user',
  '-a', '--assignee', '-A', '--author', '-l', '--label', '-S', '--search', '--hostname', '--header',
  '--cache', '-j', '--job', '--status', '--commit', '--created', '--owner', '--language', '--sort',
  '--order', '--match', '--visibility', '--topic', '--milestone', '--app', '--mention', '--attempt',
]);

const GH_STATUS_VALUE_FLAGS = new Set(['-o', '--org', '-e', '--exclude']);

// `-w` is --web everywhere except `gh run list`, where it names a workflow.
// The group and action are the first two words; check() refuses any other shape.
export function ghWords(args) {
  const withValue = new Set(GH_VALUE_FLAGS);
  const workflowFlag = args[0] === 'run' && args[1] === 'list';
  if (workflowFlag) withValue.add('-w');
  return { words: positionals(args, withValue), workflowFlag };
}

// gh's jq reads the whole environment of the process through `env` and `$ENV`.
const readsEnvironment = (expression) => /(^|[^.\w$])env\b|\$ENV\b|\$__/.test(expression);

function ghApiRejection(args) {
  for (const token of args) {
    const name = flagName(token);
    if (GH_API_WRITE_FLAGS.has(name)) {
      return `'gh api' with ${short(name, 12)} can change data; only a plain GET is allowed`;
    }
  }
  const endpoint = args[1];
  if (endpoint === undefined || isFlag(endpoint)) return "'gh api' needs an endpoint right after it";
  if (endpoint.includes('://')) return "'gh api' takes a path, not a full URL";
  const path = endpoint.split('?')[0];
  if (leavesFolder(path) || /[%\\]/.test(path)) return "'gh api' takes a plain path: no .., no encoded characters";
  if (path.replace(/^\/+/, '').toLowerCase().startsWith('graphql')) return "'gh api graphql' can run mutations";
  for (let i = 2; i < args.length; i += 1) {
    const token = args[i];
    if (!isFlag(token)) return "'gh api' takes one endpoint and nothing else";
    const name = flagName(token);
    if (!GH_API_FLAGS.has(name)) return `'gh api' does not take ${short(name, 24)} here; only a plain GET is allowed`;
    if (!GH_API_FLAGS.get(name)) continue;
    const attached = token.includes('=');
    const value = attached ? token.slice(name.length + 1) : args[i + 1];
    if (value === undefined) return `${name} needs a value`;
    if ((name === '-H' || name === '--header') && !GH_API_HEADERS.test(value)) {
      return 'only an Accept or X-GitHub-Api-Version header may be set';
    }
    if (!attached) i += 1;
  }
  return '';
}

function ghRejection(args) {
  const joined = joinedShortFlag(args);
  if (joined) return `${short(joined, 12)} is refused: ${SEPARATE} (-R OWNER/REPO, -L 5)`;
  if (args.includes('--')) return 'a command after -- is refused';
  const [group, action] = args;
  if (group === undefined) return 'no gh command was given';
  if (isFlag(group)) return 'put the command first: gh pr list --repo OWNER/REPO';
  const workflowFlag = group === 'run' && action === 'list';
  for (const token of args) {
    const name = flagName(token);
    if (name === '--web' || (name === '-w' && !workflowFlag)) return 'it opens a browser';
    if (name === '--show-token') return 'it prints a token';
  }
  for (const expression of flagValues(args, ['--jq', '-q'])) {
    if (readsEnvironment(expression)) return 'a --jq expression may not read the environment';
  }
  if (group === 'api') return ghApiRejection(args);
  if (group === 'status') {
    return positionals(args.slice(1), GH_STATUS_VALUE_FLAGS).length
      ? "'gh status' takes no subcommand" : '';
  }
  const allowed = Object.hasOwn(GH_READS, group) ? GH_READS[group] : null;
  if (!allowed) return `'gh ${short(group, 24)}' is not a read this laptop runs`;
  if (action === undefined || isFlag(action)) return `'gh ${group}' needs its subcommand right after it`;
  if (!allowed.includes(action)) return `'gh ${group} ${short(action, 24)}' is not a read`;
  if (group === 'auth' && args.includes('-t')) return 'it prints a token';
  // gh takes a pull request, issue or repository as a URL, and then reads the
  // host and owner from the URL, whatever --repo says.
  if (args.some((t) => !isFlag(t) && (t.includes('://') || /^[\w.-]+@[\w.-]+:/.test(t)))) {
    return 'name the repository with --repo OWNER/REPO, not a URL';
  }
  return '';
}

// ---------------------------------------------------------------- entry

const RULES = {
  aws: awsRejection, kubectl: kubectlRejection, gh: ghRejection,
  gcloud: gcloudRejection, az: azRejection, api: apiRejection,
};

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
