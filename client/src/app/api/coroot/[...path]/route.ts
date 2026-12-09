import { connectorProxy } from '@/lib/connector-proxy';

const proxyToBackend = connectorProxy('/coroot', 'api/coroot');

export const GET = proxyToBackend;
export const POST = proxyToBackend;
export const PUT = proxyToBackend;
export const DELETE = proxyToBackend;
