import { NextRequest } from "next/server";
import { forwardScopedRequest } from "@/lib/backend-proxy";

async function proxy(
  request: NextRequest,
  { params }: { params: Promise<{ path?: string[] }> },
) {
  const { path } = await params;
  return forwardScopedRequest(request, "/api/org/connector-access", path, "connector access");
}

export const GET = proxy;
export const PUT = proxy;
