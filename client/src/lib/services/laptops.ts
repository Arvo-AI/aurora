import { apiRequest } from '@/lib/services/api-client';

export interface LaptopProgram {
  program: string;
  /** The profiles, clusters or GitHub hosts Aurora may read through. */
  inScope: string[];
}

export interface Laptop {
  id: string;
  name: string;
  /** Whose logins it acts with: their name, or their email. */
  owner: string;
  mine: boolean;
  /** Off: it runs commands for its owner only. On: for the whole organization. */
  shared: boolean;
  online: boolean;
  lastSeenAt: string | null;
  connectedAt: string | null;
  cliVersion: string;
  platform: string;
  programs: LaptopProgram[];
  /** Tools found on the laptop that Aurora does not run. */
  foundNotRun: string[];
}

export interface LaptopList {
  /** False when the laptop runner is turned off on this install. */
  enabled: boolean;
  laptops: Laptop[];
}

export interface NewLaptop {
  id: string;
  /** Shown once: the server keeps only its hash. */
  token: string;
  command: string;
}

const API_BASE = '/api/laptops';
const CONNECTED_FLAG = 'isLaptopConnected';

// A POST that already created a token must not be replayed.
const ONCE = { retries: 0 } as const;

function setConnectedFlag(connected: boolean): void {
  if (globalThis.window === undefined) return;
  if (connected) localStorage.setItem(CONNECTED_FLAG, 'true');
  else localStorage.removeItem(CONNECTED_FLAG);
  window.dispatchEvent(new Event('laptopStateChanged'));
}

export const laptopService = {
  async list(): Promise<LaptopList> {
    const data = await apiRequest<LaptopList>(API_BASE, { cache: 'no-store' });
    const laptops = data?.laptops ?? [];
    setConnectedFlag(laptops.length > 0);
    return { enabled: data?.enabled ?? false, laptops };
  },

  async add(name: string): Promise<NewLaptop> {
    return apiRequest<NewLaptop>(API_BASE, {
      ...ONCE,
      method: 'POST',
      body: JSON.stringify({ name }),
    });
  },

  async setShared(id: string, shared: boolean): Promise<void> {
    await apiRequest(`${API_BASE}/${encodeURIComponent(id)}`, {
      ...ONCE,
      method: 'PATCH',
      body: JSON.stringify({ shared }),
    });
  },

  async disconnect(id: string): Promise<void> {
    await apiRequest(`${API_BASE}/${encodeURIComponent(id)}`, { ...ONCE, method: 'DELETE' });
  },
};
