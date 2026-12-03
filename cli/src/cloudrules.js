// What this laptop runs of gcloud and az: reads, decided by the shape of the
// command. The lists are in clouds.json, shared with Aurora's server
// (server/services/laptop/cloudrules.py holds the same rules).
//
// Neither CLI can be listed command by command, so two things are fixed:
//   - the words that name the command come first and next to each other, are
//     names of things from a list (never of actions), and end in one reading
//     verb. `gcloud compute instances delete list` is refused because `delete`
//     is not the name of a thing;
//   - gcloud: a flag is written --name=value or stands alone, and every flag
//     is on the list, so no flag can take the next word as its value.
//     az: a command has no bare operands at all, a flag is never shortened,
//     and no value is read from a file (@file).

import { readFileSync } from 'node:fs';

export const CLOUDS = JSON.parse(readFileSync(new URL('./clouds.json', import.meta.url), 'utf8'));

const CREDENTIAL = new Set(CLOUDS.credential_words);
const WORD = /^[a-z][a-z0-9-]*$/;
const short = (text, n = 40) => String(text).slice(0, n);
const namesCredential = (word) => word.split('-').some((part) => CREDENTIAL.has(part))
  || CLOUDS.credential_phrases.some((phrase) => word.includes(phrase));
const CREDENTIAL_REASON = 'it returns a credential, key, secret or token';

// ---------------------------------------------------------------- gcloud

const G = CLOUDS.gcloud;
const G_GROUPS = new Set(G.groups);
const G_VERBS = new Set(G.verbs);
const G_VALUE = new Set(G.value_flags);
const G_SWITCH = new Set(G.switches);
const G_NAMED = new Set(G.named);
const G_NAMED_VERBS = new Set(G.named.map((n) => n.split(' ').pop()));

// { problem } or { path, verb, operands, flags } with flags as [name, value|null].
export function gcloudCommand(args) {
  const first = args.findIndex((t) => t.startsWith('-'));
  const words = first < 0 ? args : args.slice(0, first);
  const rest = first < 0 ? [] : args.slice(first);
  const bare = rest.find((t) => !t.startsWith('--'));
  if (bare !== undefined) {
    return { problem: bare.startsWith('-')
      ? `write ${short(bare, 12)} as a full --flag: one-letter flags are refused`
      : `'${short(bare)}' comes after a flag: put the command and what it names first, and write each flag as --name=value` };
  }
  const path = G.tracks.includes(words[0]) ? words.slice(1) : words;
  const end = path.findIndex((w) => G_VERBS.has(w) || G_NAMED_VERBS.has(w));
  if (end < 0) {
    return { problem: `gcloud reads end in ${G.verbs.join(' or ')} (or one of: ${G.named.join('; ')})` };
  }
  const groups = path.slice(0, end);
  const verb = path[end];
  const operands = path.slice(end + 1);
  for (const group of groups) {
    if (!WORD.test(group)) return { problem: `'${short(group)}' is not a gcloud command group` };
    if (namesCredential(group)) return { problem: CREDENTIAL_REASON };
    if (!G_GROUPS.has(group)) {
      return { problem: `'${short(group)}' is not a gcloud group this laptop reads` };
    }
  }
  if (!groups.length) return { problem: 'name what to read, for example: gcloud compute instances list' };
  if (!G_VERBS.has(verb) && !G_NAMED.has([...groups, verb].join(' '))) {
    return { problem: `'${[...groups, verb].join(' ').slice(0, 60)}' is not a gcloud read this laptop runs` };
  }
  if (operands.length > G.max_operands) return { problem: 'too many names after the command' };
  const flags = [];
  for (const token of rest) {
    const at = token.indexOf('=');
    const name = at < 0 ? token : token.slice(0, at);
    if (Object.hasOwn(G.refused_flags, name)) return { problem: `${name} is refused: ${G.refused_flags[name]}` };
    if (G_VALUE.has(name)) {
      if (at < 0) return { problem: `write ${name}=VALUE as one word` };
      flags.push([name, token.slice(at + 1)]);
    } else if (G_SWITCH.has(name)) {
      if (at >= 0) return { problem: `${name} takes no value` };
      flags.push([name, null]);
    } else {
      return { problem: `${short(name)} is not a flag this laptop passes to gcloud` };
    }
  }
  const seen = flags.map(([name]) => name);
  const twice = seen.find((name, i) => seen.indexOf(name) !== i);
  if (twice) return { problem: `${twice} is given twice` };
  return { groups, verb, operands, flags };
}

export function gcloudRejection(args) {
  return gcloudCommand(args).problem || '';
}

// ---------------------------------------------------------------- az

const A = CLOUDS.az;
const A_GROUPS = new Set(A.groups);
const A_VERB = new RegExp(A.verbs);
const A_NAMED = new Set(A.named);
const A_REFUSED = Object.entries(A.refused_flags);
export const AZ_PIN = A.pin;

// { problem } or { path, tokens } where tokens is everything after the path.
export function azCommand(args) {
  const first = args.findIndex((t) => t.startsWith('-'));
  const path = first < 0 ? args : args.slice(0, first);
  const tokens = first < 0 ? [] : args.slice(first);
  if (!path.length) return { problem: 'name what to read, for example: az vm list' };
  for (const word of path) {
    if (!WORD.test(word)) return { problem: `'${short(word)}' is not an az command word` };
    if (namesCredential(word)) return { problem: CREDENTIAL_REASON };
  }
  const command = path.join(' ');
  const verb = path[path.length - 1];
  const groups = path.slice(0, -1);
  if (!A_NAMED.has(command)) {
    if (!groups.length || !A_VERB.test(verb)) {
      return { problem: `az reads end in list or show (or one of: ${A.named.join('; ')})` };
    }
    const unknown = groups.find((group) => !A_GROUPS.has(group));
    if (unknown) return { problem: `'${short(unknown)}' is not an az group this laptop reads` };
  }
  for (const token of tokens) {
    // az loads a file for a word that starts with @, and for the part after its first =.
    if (/^([^=]*=)?@/.test(token)) return { problem: 'a value read from a file (@file) is refused' };
    if (!token.startsWith('-') || /^-\d/.test(token)) continue;
    if (!token.startsWith('--')) {
      if (token.length !== 2) return { problem: `write ${short(token, 12)} as one letter, with its value as the next word` };
      if (Object.hasOwn(A.refused_letters, token)) return { problem: A.refused_letters[token] };
      continue;
    }
    const name = token.split('=', 1)[0];
    if (name.length < 3) return { problem: 'a bare -- is refused' };
    if (namesCredential(name.slice(2))) return { problem: `${short(name)} is refused: it carries or returns a credential` };
    if (name === A.pin.flag) continue;
    for (const [full, reason] of A_REFUSED) {
      if (full === name) return { problem: `${name} is refused: ${reason}` };
      if (full.startsWith(name)) return { problem: `${name} is refused: az reads it as ${full}` };
    }
    // az accepts a shortened flag, so the one that names the login is written in full.
    if (A.pin.flag.startsWith(name)) {
      return { problem: `write ${A.pin.flag} in full: shortened flags are refused` };
    }
  }
  return { path, command, tokens };
}

export function azRejection(args) {
  return azCommand(args).problem || '';
}
