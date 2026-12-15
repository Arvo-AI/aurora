import { NextRequest } from "next/server";
import { forwardScopedRequest } from "@/lib/backend-proxy";

async function proxy(
  request: NextRequest,
  { params }: { params: Promise<{ path?: string[] }> },
) {
  const { path } = await params;
  return forwardScopedRequest(request, "/api/org/teams", path, "org teams");
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const DELETE = proxy;
