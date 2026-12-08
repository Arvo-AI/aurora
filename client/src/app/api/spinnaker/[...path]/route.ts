import { connectorProxy } from '@/lib/connector-proxy';

const proxyToBackend = connectorProxy('/spinnaker', 'api/spinnaker');

export const GET = proxyToBackend;
export const POST = proxyToBackend;
export const PUT = proxyToBackend;
export const DELETE = proxyToBackend;
