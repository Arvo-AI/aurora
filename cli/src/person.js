// `aurora ask` and `aurora api`: a person at this terminal using Aurora itself.
//
// These two do not touch the laptop, and nothing the server sends can start
// them. They use the person's own key (AURORA_API_KEY), never this laptop's
// token: that one belongs to the machine and answers only /cli/v1.

const WAIT_MS = 60 * 60 * 1000;

function createClient({ env, fetchImpl = globalThis.fetch }) {
  const key = env.AURORA_API_KEY;
  const url = String(env.AURORA_API_URL || '').replace(/\/+$/, '');
  if (!key || !url) {
    throw new Error('Set AURORA_API_KEY and AURORA_API_URL first. An admin makes the key in Aurora: Organization, MCP.');
  }
  return async (method, route, body) => {
    const response = await fetchImpl(`${url}/v1${route}`, {
      method,
      headers: { Authorization: `Bearer ${key}`, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(70000),
      redirect: 'error',
    }).catch((error) => { throw new Error(`Could not reach Aurora at ${url} (AURORA_API_URL): ${error.message}`); });
    const text = await response.text();
    let data;
    try { data = text ? JSON.parse(text) : {}; } catch { data = { error: `Aurora answered ${response.status}` }; }
    return { ok: response.ok, data };
  };
}

export async function api([method = '', route = ''], options, { env, deps = {} }) {
  const verb = method.toUpperCase();
  if (!/^(GET|POST|PUT|PATCH|DELETE)$/.test(verb) || !route.startsWith('/')) {
    throw new Error('Usage: aurora api METHOD /path [-d JSON]. Find a path: aurora api GET "/api/routes?q=invite+member"');
  }
  return createClient({ env, fetchImpl: deps.fetch })(verb, route, options.d === undefined ? undefined : JSON.parse(options.d));
}

export async function ask(words, options, { env, deps = {} }) {
  const message = words.join(' ').trim();
  if (!message) throw new Error('Usage: aurora ask "your question" [--mode agent] [--session ID]');
  const client = createClient({ env, fetchImpl: deps.fetch });
  const call = async (...args) => {
    const { ok, data } = await client(...args);
    if (!ok) throw new Error(typeof data.error === 'string' ? data.error : 'Aurora refused the request.');
    return data;
  };
  const session = options.session || (await call('POST', '/chat_api/sessions', { title: message.slice(0, 60) })).id;
  const at = `/chat_api/sessions/${encodeURIComponent(session)}/messages`;
  const { seq } = await call('POST', at, { message, mode: options.mode || 'ask' });
  const until = Date.now() + WAIT_MS;
  let failed = 0;
  for (let polls = 0; Date.now() < until; polls += 1) {
    // Every poll counts against the key's daily limit, so a long wait looks less often.
    await (deps.sleep || ((ms) => new Promise((done) => { setTimeout(done, ms); })))(polls < 12 ? 5000 : 15000);
    let now;
    try {
      now = await call('GET', `${at}?after=${seq + 1}`);
      failed = 0;
    } catch (error) { // Aurora is still working on it, whatever happened to one look
      failed += 1;
      if (failed < 10) continue;
      return { ok: false, session, answer: error.message };
    }
    if (now.status !== 'in_progress') {
      const answer = now.messages.filter((m) => m.sender !== 'user' && m.text).map((m) => m.text).join('\n\n');
      return { ok: now.status !== 'error' && Boolean(answer), session, answer: answer || 'Aurora did not finish an answer.' };
    }
  }
  return { ok: false, session, answer: 'Aurora is still working. The answer will be in this chat.' };
}
