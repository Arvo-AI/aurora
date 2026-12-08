import { NextRequest } from "next/server";
import { forwardScopedRequest } from "@/lib/backend-proxy";

// Proxies /api/teams/channels/** to the Flask backend /teams/channels/**.
// Kept separate from /api/teams (connect/status/disconnect) so channel-management
// endpoints reach the backend through the required proxy boundary.
async function handler(
  request: NextRequest,
  { params }: { params: Promise<{ path?: string[] }> },
) {
  const { path } = await params;
  return forwardScopedRequest(request, "/teams/channels", path, "teams");
}

export { handler as GET, handler as POST, handler as PUT, handler as DELETE };
