import { NextRequest, NextResponse } from 'next/server';
import { forwardPublicRequest, forwardRequest } from '@/lib/backend-proxy';

type Context = { params: Promise<{ action: string }> };

export async function GET(request: NextRequest, context: Context) {
  const { action } = await context.params;
  switch (action) {
    case 'setup-script':
      return forwardPublicRequest(request, 'GET', '/azure/setup-script', 'azure-setup');
    case 'setup-script-ps1':
      return forwardPublicRequest(request, 'GET', '/azure/setup-script-ps1', 'azure-setup');
    case 'fetch_data':
      return forwardRequest(request, 'GET', '/azure/fetch_data', 'azure-data');
    case 'clusters':
      return forwardRequest(request, 'GET', '/azure/clusters', 'azure-clusters');
    default:
      return NextResponse.json({ error: 'Not found' }, { status: 404 });
  }
}

export async function POST(request: NextRequest, context: Context) {
  if ((await context.params).action !== 'login') {
    return NextResponse.json({ error: 'Not found' }, { status: 404 });
  }
  return forwardRequest(request, 'POST', '/azure/login', 'azure-login');
}
