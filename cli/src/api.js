// The only network calls the CLI makes: to the Aurora it was set up against.

import { CLI_VERSION } from './config.js';

export class ApiError extends Error {
  constructor(message, status, code) {
    super(message);
    this.status = status;
    this.code = code || '';
  }
}

export function createApi({ url, token = '', fetchImpl = globalThis.fetch, timeoutMs = 20000 }) {
  async function call(method, route, body) {
    const headers = { 'User-Agent': `aurora-cli/${CLI_VERSION}`, Accept: 'application/json' };
    if (token) headers.Authorization = `Bearer ${token}`;
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    let response;
    try {
      response = await fetchImpl(`${url}/cli/v1${route}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: AbortSignal.timeout(timeoutMs),
        redirect: 'error',
      });
    } catch (error) {
      throw new ApiError(`could not reach Aurora at ${url}: ${error?.cause?.code || error?.name || 'network error'}`, 0);
    }
    let data = null;
    try {
      data = await response.json();
    } catch {
      data = null;
    }
    if (!response.ok) {
      throw new ApiError(data?.error || `Aurora answered ${response.status}`, response.status, data?.code);
    }
    return data || {};
  }

  return {
    createAccount: (body) => call('POST', '/accounts', body),
    poll: (results) => call('POST', '/poll', { results }),
    putInventory: (inventory) => call('PUT', '/inventory', inventory),
    findings: () => call('GET', '/findings'),
    ackFindings: (ids) => call('POST', '/findings/ack', { ids }),
    status: () => call('GET', '/status'),
    // A fresh link to claim a workspace made with no account. The one before it stops working.
    claimLink: () => call('POST', '/claim-link'),
    disconnect: () => call('DELETE', '/install'),
  };
}
