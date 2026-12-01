/**
 * Every feature that can be turned on or off, read from and written to the same
 * routes its own page uses (a connector's page, Settings, Slack's Manage page),
 * so a switch here and the switch there always show the same thing.
 *
 * Features are loaded in groups, one per page they come from. A connector's
 * group is only loaded when that connector is connected. Settings made per item
 * (filters, each of Aurora's own checks) stay on their own page, which each
 * group's heading links to. Who may do what (roles, command rules, tool
 * permissions) is not a feature: it stays in Settings.
 */
import { ALERTING_KEY, ALERTING_STOPS, alertingFetcher } from '@/components/DynamicAlerting';
import { isIncidentPreventionEnabled } from '@/lib/feature-flags';
import { queryClient } from '@/lib/query';
import { postbackAccessMessage, type IncidentIoRcaSettings } from '@/lib/services/incident-io';
import { serviceNowService, type ServiceNowRcaSettings } from '@/lib/services/servicenow';

/** The lowest role that may change a feature. The server enforces it too. */
export type Need = 'admin' | 'editor' | 'anyone';

interface Base {
  readonly id: string;
  /** Where the feature comes from: a connector's name, or Aurora itself. Features are grouped by it. */
  readonly source: string;
  readonly name: string;
  /** One or two sentences, shown when the name is pointed at. */
  readonly description: string;
  readonly need: Need;
  /** A few words beside the control when its value alone would mislead (a filter mode with no filters). */
  readonly note?: string;
  /** Set when nobody with this session can change it; says why. */
  readonly locked?: string;
}
export interface SwitchFeature extends Base {
  readonly control: 'switch';
  readonly on: boolean;
  readonly set: (on: boolean) => Promise<void>;
}
export interface ChoiceFeature extends Base {
  readonly control: 'choice';
  readonly value: string;
  readonly options: readonly { readonly value: string; readonly label: string }[];
  /** The option that means "does nothing", when the choice has one. */
  readonly offValue?: string;
  /** The selected option does nothing as things stand (a filter mode with no filters): it counts as off. */
  readonly idle?: boolean;
  readonly set: (value: string) => Promise<void>;
}
/** A feature whose switch needs steps only its own page walks through: shown with the way there. */
export interface LinkFeature extends Base {
  readonly control: 'link';
  readonly summary: string;
  readonly href: string;
}
/** One switch per item, folded under one row. */
export interface GroupFeature extends Base {
  readonly control: 'group';
  readonly noun: readonly [string, string];
  readonly items: readonly SwitchFeature[];
}
export type Feature = SwitchFeature | ChoiceFeature | LinkFeature | GroupFeature;

export interface FeatureLoader {
  readonly id: string;
  readonly source: string;
  /** The connector that must be connected for this group to exist. */
  readonly connector?: string;
  readonly load: () => Promise<Feature[]>;
}

// ─── Requests ────────────────────────────────────────────────────────

/** JSON request that keeps the server's own error text, so a refusal can be shown as it was given. */
async function request<T>(url: string, method = 'GET', body?: unknown): Promise<T> {
  const res = await fetch(url, {
    method,
    credentials: 'include',
    cache: 'no-store',
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data: unknown = null;
  try {
    data = await res.json();
  } catch {
    // Not JSON: the status is all there is.
  }
  if (!res.ok) {
    const text = (data as { error?: unknown } | null)?.error;
    throw new Error(typeof text === 'string' && text ? text : `Request failed (${res.status})`);
  }
  return data as T;
}

const send = async (url: string, method: string, body: unknown): Promise<void> => {
  await request<unknown>(url, method, body);
};

const PREFS = '/api/proxy/user-preferences';

async function readPrefs(keys: readonly string[]): Promise<Record<string, unknown>> {
  const params = new URLSearchParams();
  keys.forEach((key) => params.append('keys', key));
  const data = await request<{ preferences?: Record<string, unknown> }>(`${PREFS}/batch?${params.toString()}`);
  return data.preferences ?? {};
}

const writePref = (key: string, value: unknown) => send(PREFS, 'POST', { key, value });

/** A stored switch: never saved means the default the backend uses. */
function prefOn(value: unknown, fallback: boolean): boolean {
  if (value === null || value === undefined) return fallback;
  if (typeof value === 'boolean') return value;
  return value === 'true';
}

// ─── Email ───────────────────────────────────────────────────────────

const EMAIL_SWITCHES: readonly (readonly [key: string, name: string, description: string])[] = [
  ['rca_email_notifications', 'Investigation complete', 'Receive an email when Aurora finishes an RCA investigation.'],
  ['rca_email_start_notifications', 'Investigation started', 'Also receive an email when Aurora begins an investigation.'],
  ['action_email_start_notifications', 'Action started', 'Receive an email when an Aurora Action begins running.'],
  ['action_email_notifications', 'Action complete', 'Receive an email when an Aurora Action finishes running.'],
];

const email: FeatureLoader = {
  id: 'email',
  source: 'Email',
  load: async () => {
    const prefs = await readPrefs(EMAIL_SWITCHES.map(([key]) => key));
    return EMAIL_SWITCHES.map(([key, name, description]): SwitchFeature => ({
      id: key, source: 'Email', name, description, need: 'editor',
      control: 'switch', on: prefOn(prefs[key], false), set: (on) => writePref(key, on),
    }));
  },
};

// ─── Slack, Teams, Google Chat ───────────────────────────────────────

const CARD_MODES = [
  { value: 'never', label: 'Never' },
  { value: 'start', label: 'On start' },
  { value: 'end', label: 'On end' },
  { value: 'both', label: 'On start and end' },
] as const;

/** When a status card is posted: two stored switches (start, end) shown as one choice, as on the Manage page. */
function cardTiming(
  platform: 'slack' | 'teams', source: string, event: 'investigation' | 'action',
  name: string, description: string, prefs: Record<string, unknown>,
): ChoiceFeature {
  const startKey = `${platform}_${event}_start_notifications`;
  const endKey = `${platform}_${event}_complete_notifications`;
  const start = prefOn(prefs[startKey], true);
  const end = prefOn(prefs[endKey], true);
  let value = 'never';
  if (start && end) value = 'both';
  else if (start) value = 'start';
  else if (end) value = 'end';
  return {
    id: `${platform}-${event}-cards`, source, name, description, need: 'editor',
    control: 'choice', value, options: CARD_MODES, offValue: 'never',
    set: async (mode) => {
      await Promise.all([
        writePref(startKey, mode === 'start' || mode === 'both'),
        writePref(endKey, mode === 'end' || mode === 'both'),
      ]);
    },
  };
}

const cardKeys = (platform: 'slack' | 'teams') => (['investigation', 'action'] as const).flatMap((event) => [
  `${platform}_${event}_start_notifications`, `${platform}_${event}_complete_notifications`,
]);

const SLACK_GUESTS = 'slack_allow_unregistered';

const slack: FeatureLoader = {
  id: 'slack',
  source: 'Slack',
  connector: 'slack',
  load: async () => {
    const prefs = await readPrefs([...cardKeys('slack'), SLACK_GUESTS]);
    return [
      cardTiming('slack', 'Slack', 'investigation', 'Investigation cards',
        'Status cards in your incidents channel when Aurora runs an RCA.', prefs),
      cardTiming('slack', 'Slack', 'action', 'Action cards',
        'Status cards in your incidents channel when an Aurora Action runs.', prefs),
      {
        id: SLACK_GUESTS, source: 'Slack', name: 'People without an account',
        description: "A Slack member whose email isn't an Aurora user can still @mention Aurora. Those questions run as a general viewer.",
        need: 'admin', control: 'switch',
        on: prefOn(prefs[SLACK_GUESTS], true), set: (on) => writePref(SLACK_GUESTS, on),
      },
    ];
  },
};

const teams: FeatureLoader = {
  id: 'teams',
  source: 'Microsoft Teams',
  connector: 'teams',
  load: async () => {
    const prefs = await readPrefs(cardKeys('teams'));
    return [
      cardTiming('teams', 'Microsoft Teams', 'investigation', 'Investigation cards',
        'Status cards in your incidents channel when Aurora runs an RCA.', prefs),
      cardTiming('teams', 'Microsoft Teams', 'action', 'Action cards',
        'Status cards in your incidents channel when an Aurora Action runs.', prefs),
    ];
  },
};

const GOOGLE_CHAT_NOTICES = 'google_chat_investigation_notifications';

const googleChat: FeatureLoader = {
  id: 'google_chat',
  source: 'Google Chat',
  connector: 'google_chat',
  load: async () => {
    const prefs = await readPrefs([GOOGLE_CHAT_NOTICES]);
    return [{
      id: GOOGLE_CHAT_NOTICES, source: 'Google Chat', name: 'Investigation notices',
      description: 'Post in Google Chat when Aurora starts and finishes an investigation.',
      need: 'editor', control: 'switch',
      on: prefOn(prefs[GOOGLE_CHAT_NOTICES], true), set: (on) => writePref(GOOGLE_CHAT_NOTICES, on),
    }];
  },
};

// ─── Text messages ───────────────────────────────────────────────────

// On until someone turns them off: an organization opts in by adding a number.
const TEXT_SWITCHES: readonly (readonly [key: string, name: string, description: string])[] = [
  ['rca_text_notifications', 'Texts', "Text the organization's confirmed phone numbers about incidents."],
  ['rca_text_start_notifications', 'Investigation start', 'Also text when an investigation begins, not only when it ends.'],
  ['rca_text_dynamic_alerting', 'Dynamic alerting', 'Text when Aurora decides on its own that something is worth a look.'],
];

const text: FeatureLoader = {
  id: 'text',
  source: 'Text Messages',
  connector: 'text',
  load: async () => {
    const prefs = await readPrefs(TEXT_SWITCHES.map(([key]) => key));
    return TEXT_SWITCHES.map(([key, name, description]): SwitchFeature => ({
      id: key, source: 'Text Messages', name, description, need: 'editor',
      control: 'switch', on: prefOn(prefs[key], true), set: (on) => writePref(key, on),
    }));
  },
};

/** The dynamic alerting level: the same answer, and the same cache, as the bar in Settings. */
const alerting: FeatureLoader = {
  id: 'alerting',
  source: 'Slack',
  load: async () => {
    // Read it directly and then share the answer: asking the shared cache to re-read would cancel
    // any request for it already under way, this one's own earlier attempt included.
    const data = await alertingFetcher(ALERTING_KEY, new AbortController().signal);
    queryClient.set(ALERTING_KEY, data);
    // Off for the install, or Slack is not connected: there is nothing to set.
    if (!data.enabled) return [];
    return [{
      id: 'dynamic-alerting', source: 'Slack', name: 'Dynamic alerting',
      description: 'What Aurora does in your Slack channels without being asked.',
      need: 'admin', locked: data.can_set_level ? undefined : 'Only an admin can change this.',
      control: 'choice', value: data.level,
      options: ALERTING_STOPS.map((stop) => ({ value: stop.key, label: stop.name })), offValue: 'off',
      set: (level) => send('/api/detection/chat-level', 'POST', { level }),
    }];
  },
};

// ─── Jira, ServiceNow, incident.io, PagerDuty ────────────────────────

const RCA_MODES = [
  { value: 'filters', label: 'Matching filters' },
  { value: 'auto', label: 'Aurora decides' },
] as const;

/** Matching filters with no filters investigates nothing: said beside the choice. */
const NO_FILTERS = 'No filters: off';

interface JiraSettings {
  jiraMode?: string;
  commentBack?: boolean;
  rcaMode?: string;
  rcaRules?: unknown[];
}

const jira: FeatureLoader = {
  id: 'jira',
  source: 'Jira',
  connector: 'jira',
  load: async () => {
    const url = '/api/jira/settings';
    const settings = await request<JiraSettings>(url);
    const mode = settings.rcaMode === 'auto' ? 'auto' : 'filters';
    const noFilters = mode === 'filters' && (settings.rcaRules?.length ?? 0) === 0;
    const commentBack = settings.commentBack === true;
    const features: Feature[] = [
      {
        id: 'jira-rca-mode', source: 'Jira', name: 'Automatic RCA',
        description: 'Which Jira tickets Aurora investigates on its own: the ones matching your filters, or the ones it judges worth it. The filters are on the Jira page.',
        need: 'editor', control: 'choice', value: mode, options: RCA_MODES,
        note: noFilters ? NO_FILTERS : undefined, idle: noFilters,
        set: (rcaMode) => send(url, 'PUT', { rcaMode }),
      },
      {
        id: 'jira-comment-back', source: 'Jira', name: 'Comment back on Jira tickets',
        description: 'After an investigation, post the RCA onto the matching ticket. Comments are posted by the account that connected Jira.',
        need: 'editor', control: 'switch', on: commentBack,
        set: (on) => send(url, 'PUT', { commentBack: on }),
      },
    ];
    if (commentBack) {
      features.push({
        id: 'jira-write-scope', source: 'Jira', name: 'Write scope',
        description: 'Comment only adds comments to existing issues. Create & comment also creates new issues and links related ones.',
        need: 'editor', control: 'choice', value: settings.jiraMode === 'full' ? 'full' : 'comment_only',
        options: [{ value: 'comment_only', label: 'Comment only' }, { value: 'full', label: 'Create & comment' }],
        set: (jiraMode) => send(url, 'PUT', { jiraMode }),
      });
    }
    return features;
  },
};

const serviceNow: FeatureLoader = {
  id: 'servicenow',
  source: 'ServiceNow',
  connector: 'servicenow',
  load: async () => {
    const settings = await serviceNowService.getRcaSettings();
    const update = async (patch: Partial<ServiceNowRcaSettings>) => { await serviceNowService.updateRcaSettings(patch); };
    const auto = settings.rcaMode === 'auto';
    const noFilters = !auto && (settings.rcaRules?.length ?? 0) === 0;
    const features: Feature[] = [
      {
        id: 'servicenow-rca-mode', source: 'ServiceNow', name: 'Automatic RCA',
        description: 'Which new ServiceNow incidents Aurora investigates on its own. The filters are on the ServiceNow page.',
        need: 'editor', control: 'choice', value: auto ? 'auto' : 'filters', options: RCA_MODES,
        note: noFilters ? NO_FILTERS : undefined, idle: noFilters,
        set: (rcaMode) => update({ rcaMode: rcaMode === 'auto' ? 'auto' : 'filters' }),
      },
      {
        id: 'servicenow-work-notes', source: 'ServiceNow', name: 'Post work notes on ServiceNow incidents',
        description: 'Aurora posts the root cause as a work note when an investigation finishes, and may post work notes during unattended investigations.',
        need: 'editor', control: 'switch', on: settings.workNotesEnabled,
        set: (on) => update({ workNotesEnabled: on }),
      },
    ];
    if (settings.workNotesEnabled) {
      features.push({
        id: 'servicenow-write-scope', source: 'ServiceNow', name: 'Write scope',
        description: 'Work notes only adds notes to existing incidents. Create & update also lets Aurora create incidents and change state, priority and assignment.',
        need: 'editor', control: 'choice', value: settings.writeMode === 'full' ? 'full' : 'notes_only',
        options: [{ value: 'notes_only', label: 'Work notes only' }, { value: 'full', label: 'Create & update incidents' }],
        set: (writeMode) => update({ writeMode: writeMode === 'full' ? 'full' : 'notes_only' }),
      });
      if (settings.writeMode === 'full') {
        features.push({
          id: 'servicenow-resolve-sync', source: 'ServiceNow', name: 'Resolve in ServiceNow',
          description: "Resolve the ServiceNow incident when it's resolved in Aurora, with the root cause as close notes.",
          need: 'editor', control: 'switch', on: settings.resolveSync,
          set: (on) => update({ resolveSync: on }),
        });
      }
    }
    return features;
  },
};

const incidentIo: FeatureLoader = {
  id: 'incidentio',
  source: 'incident.io',
  connector: 'incidentio',
  load: async () => {
    const url = '/api/incident-io/rca-settings';
    const settings = await request<IncidentIoRcaSettings>(url);
    const put = (patch: Partial<IncidentIoRcaSettings>) => request<IncidentIoRcaSettings>(url, 'PUT', patch);
    const features: Feature[] = [{
      id: 'incidentio-rca', source: 'incident.io', name: 'Automatic RCA',
      description: 'Automatically investigate new incidents with Aurora.',
      need: 'editor', control: 'switch', on: settings.rcaEnabled === true,
      set: async (on) => { await put({ rcaEnabled: on }); },
    }];
    // The rest only apply, and only show on the incident.io page, while automatic RCA is on.
    if (settings.rcaEnabled !== true) return features;
    features.push(
      {
        id: 'incidentio-alert-rca', source: 'incident.io', name: 'Investigate alerts',
        description: 'Run RCA on incident.io alerts, not just declared incidents. The minimum priority is on the incident.io page.',
        need: 'editor', control: 'switch', on: settings.alertRcaEnabled === true,
        set: async (on) => { await put({ alertRcaEnabled: on }); },
      },
      {
        id: 'incidentio-postback', source: 'incident.io', name: 'Post RCA to incident.io',
        description: 'When an investigation completes, Aurora posts the root cause as an incident update, or as an alert note if the alert only escalated.',
        need: 'editor', control: 'switch', on: settings.postbackEnabled === true,
        set: async (on) => {
          const result = await put({ postbackEnabled: on });
          // The key can write nowhere, so the server left it off.
          if (on && (result.postbackRefused || !result.postbackEnabled)) {
            const why = postbackAccessMessage(result.postbackAccess);
            throw new Error(why ? `${why.consequence} ${why.permission}` : "The API key can't write back to incidents or alerts.");
          }
        },
      },
    );
    return features;
  },
};

const PAGERDUTY_NOTES = 'pagerduty_incident_notes';

const pagerDuty: FeatureLoader = {
  id: 'pagerduty',
  source: 'PagerDuty',
  connector: 'pagerduty',
  load: async () => {
    const prefs = await readPrefs([PAGERDUTY_NOTES]);
    return [{
      id: PAGERDUTY_NOTES, source: 'PagerDuty', name: 'Post RCA notes to PagerDuty',
      description: 'Aurora adds one note per incident when an investigation completes. Notes cannot be edited or deleted once posted, and need a PagerDuty user token with write access.',
      need: 'editor', control: 'switch', on: prefOn(prefs[PAGERDUTY_NOTES], false),
      // Turning it on goes through the route that checks the token can write; off is the stored switch.
      set: (on) => (on ? send('/api/pagerduty/notes/enable', 'POST', {}) : writePref(PAGERDUTY_NOTES, false)),
    }];
  },
};

// ─── Sources with one switch: investigate what this source sends ─────

function rcaSwitch(
  connector: string, source: string, name: string, description: string,
): FeatureLoader {
  const url = `/api/${connector}/rca-settings`;
  return {
    id: connector,
    source,
    connector,
    load: async () => {
      const settings = await request<{ rcaEnabled?: boolean }>(url);
      return [{
        id: `${connector}-rca`, source, name, description, need: 'editor',
        control: 'switch', on: settings.rcaEnabled === true,
        set: (on) => send(url, 'PUT', { rcaEnabled: on }),
      }];
    },
  };
}

// ─── Pull request review ─────────────────────────────────────────────

interface GitHubRepo {
  repo_full_name: string;
  installation_id?: number | null;
  change_gating_enabled?: boolean;
}

const PR_REVIEW = 'Aurora reviews pull requests using knowledge of your infrastructure and connected services to flag changes that could cause production incidents. Called Incident Prevention on the connector.';

const github: FeatureLoader = {
  id: 'github',
  source: 'GitHub',
  connector: 'github',
  load: async () => {
    const [config, selections] = await Promise.all([
      request<{ incident_prevention_enabled?: boolean }>('/api/proxy/github/auth-config'),
      request<{ repositories?: GitHubRepo[] }>('/api/proxy/github/repo-selections'),
    ]);
    if (config.incident_prevention_enabled !== true) return [];
    // Only settable on repositories linked through the GitHub App, as on the GitHub page.
    const repos = (selections.repositories ?? [])
      .filter((repo) => repo.installation_id !== null && repo.installation_id !== undefined)
      .sort((a, b) => a.repo_full_name.localeCompare(b.repo_full_name, undefined, { sensitivity: 'base' }));
    if (repos.length === 0) return [];
    return [{
      id: 'github-pr-review', source: 'GitHub', name: 'Pull request review',
      description: PR_REVIEW, need: 'editor', control: 'group', noun: ['repo', 'repos'],
      items: repos.map((repo): SwitchFeature => ({
        id: `github-pr-review:${repo.repo_full_name}`, source: 'GitHub', name: repo.repo_full_name,
        description: '', need: 'editor', control: 'switch', on: repo.change_gating_enabled === true,
        set: (on) => send(
          `/api/proxy/github/repo-selections/${encodeURIComponent(repo.repo_full_name)}/change-gating`, 'PUT', { enabled: on },
        ),
      })),
    }];
  },
};

/** Bitbucket's switch can need a webhook set up by hand, which its own page walks through. */
const bitbucket: FeatureLoader = {
  id: 'bitbucket',
  source: 'Bitbucket',
  connector: 'bitbucket',
  load: async () => (isIncidentPreventionEnabled() ? [{
    id: 'bitbucket-pr-review', source: 'Bitbucket', name: 'Pull request review',
    description: PR_REVIEW, need: 'editor', control: 'link', summary: 'Per repo', href: '/connectors',
  }] : []),
};

// ─── What Aurora runs by itself ──────────────────────────────────────

interface ActionRow {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  is_system?: boolean;
}

/** The built-in jobs. Reading the list also creates them for an organization that has none yet. */
const jobs: FeatureLoader = {
  id: 'jobs',
  source: 'Aurora',
  load: async () => {
    const data = await request<{ actions?: ActionRow[] }>('/api/actions');
    return (data.actions ?? [])
      .filter((action) => action.is_system === true)
      .sort((a, b) => a.name.localeCompare(b.name))
      .map((action): SwitchFeature => ({
        id: `job:${action.id}`, source: 'Aurora', name: action.name, description: action.description,
        need: 'editor', control: 'switch', on: action.enabled,
        set: (on) => send(`/api/actions/${encodeURIComponent(action.id)}`, 'PUT', { enabled: on }),
      }));
  },
};

const DISCOVERY = 'prediscovery_enabled';

const discovery: FeatureLoader = {
  id: 'discovery',
  source: 'Aurora',
  load: async () => {
    const prefs = await readPrefs([DISCOVERY]);
    return [{
      id: DISCOVERY, source: 'Aurora', name: 'Automatic discovery',
      description: 'Automatically scan connected integrations to map how your services, pipelines, and monitoring are interconnected. Manual runs still work when it is off.',
      // The same as its card in Settings, which has no role check.
      need: 'anyone', control: 'switch',
      on: prefOn(prefs[DISCOVERY], true), set: (on) => writePref(DISCOVERY, on),
    }];
  },
};

/** In the order the list shows them. Features with the same source are shown as one group. */
export const FEATURE_LOADERS: readonly FeatureLoader[] = [
  discovery,
  jobs,
  alerting,
  slack,
  teams,
  googleChat,
  text,
  github,
  bitbucket,
  jira,
  serviceNow,
  incidentIo,
  pagerDuty,
  rcaSwitch('dynatrace', 'Dynatrace', 'Alert RCA', 'Automatically investigate Dynatrace problems with Aurora.'),
  rcaSwitch('splunk', 'Splunk', 'Alert RCA', 'Automatically investigate Splunk alerts with Aurora.'),
  rcaSwitch('elastic', 'Elastic', 'Alert RCA',
    'Kibana alerts sent to the webhook create incidents and start an automatic investigation. When off, alerts are only stored.'),
  rcaSwitch('spinnaker', 'Spinnaker', 'RCA on deployment failures',
    'Automatically trigger root cause analysis when a Spinnaker pipeline fails.'),
  rcaSwitch('jenkins', 'Jenkins', 'RCA on deployment failures',
    'Automatically trigger root cause analysis when a Jenkins build fails or is unstable.'),
  rcaSwitch('cloudbees', 'CloudBees CI', 'RCA on build failures', 'Automatically investigate when a build fails.'),
  email,
];

/** A group's heading: the connector's logo, and the page that has the rest of its settings. */
export const SOURCES: Readonly<Record<string, { readonly icon?: string; readonly invert?: boolean; readonly href?: string }>> = {
  Aurora: { href: '/settings?tab=aurora' },
  Slack: { icon: '/slack.png', href: '/slack/manage' },
  'Microsoft Teams': { icon: '/microsoft-teams.svg', href: '/teams/manage' },
  'Google Chat': { icon: '/google-chat.svg', href: '/google-chat/setup' },
  'Text Messages': { href: '/text-messages' },
  GitHub: { icon: '/github-mark.svg', invert: true, href: '/connectors' },
  Bitbucket: { icon: '/bitbucket.svg', href: '/connectors' },
  Jira: { icon: '/jira.svg', href: '/jira/connect' },
  ServiceNow: { icon: '/servicenow.svg', href: '/servicenow/auth' },
  'incident.io': { icon: '/incidentio.svg', href: '/incident-io/auth' },
  PagerDuty: { icon: '/pagerduty.svg', href: '/pagerduty/auth' },
  Dynatrace: { icon: '/dynatrace.svg', href: '/dynatrace/auth' },
  Splunk: { icon: '/splunk.svg', href: '/splunk/auth' },
  Elastic: { icon: '/elastic.svg', href: '/elastic/auth' },
  Spinnaker: { icon: '/spinnaker.svg', href: '/spinnaker/auth' },
  Jenkins: { icon: '/jenkins.svg', href: '/jenkins/auth' },
  'CloudBees CI': { icon: '/cloudbees.svg', href: '/cloudbees/auth' },
  Email: { href: '/settings?tab=aurora' },
};

/** Whether a feature is doing something: what the On and Off filters go by. A link has no state of its own. */
export function isOn(feature: Feature): boolean | null {
  if (feature.control === 'switch') return feature.on;
  if (feature.control === 'choice') {
    if (feature.idle) return false;
    return feature.offValue === undefined ? true : feature.value !== feature.offValue;
  }
  if (feature.control === 'group') return feature.items.some((item) => item.on);
  return null;
}
